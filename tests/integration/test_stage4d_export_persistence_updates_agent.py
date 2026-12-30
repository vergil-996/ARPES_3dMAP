# -*- coding: utf-8 -*-
"""阶段 4D 联合验收：四口径导出数值核对、部分口径外部导出器、防同名覆盖、缺失去噪拦阻、多数据集配方复现/回滚、更新影响预检与 Agent 实时自省/越权拒绝。"""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, Mapping

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("MPLBACKEND", "Agg")

import numpy as np
from PyQt5.QtWidgets import QApplication

from bandscope.builtin.agent.contracts_introspection import inspect_plugin_contracts, live_catalog_snapshot
from bandscope.builtin.canvas.entry import CanvasPlugin
from bandscope.builtin.crop_selection.entry import CropSelectionPlugin
from bandscope.builtin.crop_selection.service import CROP_SELECTION_SERVICE
from bandscope.builtin.data.entry import DataComputePlugin
from bandscope.builtin.denoise.entry import DenoisePlugin, PIPELINE_SERVICE_ID
from bandscope.builtin.display_controls.entry import DisplayControlsPlugin
from bandscope.builtin.export.entry import COMMAND_EXPORT_PAGE, COMMAND_LIST_FORMATS, ExportPlugin
from bandscope.builtin.persistence.entry import PersistencePlugin
from bandscope.builtin.shell.entry import ShellPlugin
from bandscope.builtin.updates.entry import UpdatesPlugin
from bandscope.builtin.workspace.entry import WorkspacePlugin
from bandscope.contracts.data import AxisSpec, DatasetCandidate, PreparedDatasetResult, ReaderProbeResult
from bandscope.contracts.errors import BandScopeError, ErrorCode
from bandscope.contracts.params import ParameterFieldSpec, ParameterSchema
from bandscope.contracts.persistence import ExportReceipt
from bandscope.contracts.plugin import BandScopePlugin
from bandscope.contracts.services import (
    CORE_COMPUTE,
    CORE_DATA,
    CORE_EXPORT,
    CORE_PERSISTENCE,
    CORE_SHELL,
    CORE_UPDATES,
    CORE_WORKSPACE,
    EXT_DATA_READERS,
    EXT_DENOISE_METHODS,
    EXT_EXPORTERS,
    EXT_PATH_SAMPLERS,
)
from bandscope.kernel import lifecycle


class _ScaleDenoisePlugin(BandScopePlugin):
    def activate(self, ctx) -> None:
        schema = ParameterSchema(fields=(ParameterFieldSpec(key="factor", label="倍率", kind="float", default=2.0),))
        ctx.extensions.register(
            EXT_DENOISE_METHODS,
            "lab_4d:scale",
            lambda req: np.asarray(req.array, dtype=np.float32) * float(req.params.get("factor", 2.0)),
            version="1.0",
            accepts=">=1,<2",
            entry="scale",
            display_name="4D 测试倍率去噪",
            metadata={"schema": schema},
        )


class _TwoScopeExporter:
    """外部导出器：仅支持 page_raw 与 source_processed 两种口径，并写入 JSON 以便精确核对。"""

    exporter_id = "lab_export.two_scope"
    display_name = "实验室双口径导出"
    supported_formats = ("labjson_two",)
    supported_scopes = ("page_raw", "source_processed")
    applicable_data_kinds = ("2d", "3d", "4d")

    def export(self, page, format_id, snapshot, target_path, *, overwrite=False):
        arr = np.asarray(snapshot.array, dtype=np.float64)
        payload = {
            "format_id": format_id,
            "scope": getattr(snapshot.scope, "value", str(snapshot.scope)),
            "shape": list(arr.shape),
            "mean": float(np.mean(arr)),
            "sum": float(np.sum(arr)),
            "e_flipped": bool(getattr(snapshot, "e_flipped", False)),
            "applied_transforms": list((getattr(snapshot, "metadata", None) or {}).get("applied_transforms") or ()),
        }
        raw = json.dumps(payload).encode("utf-8")
        Path(target_path).write_bytes(raw)
        return ExportReceipt(True, ErrorCode.OK.value, "ok", path=str(target_path), format_id=format_id, bytes_written=len(raw))


class _AllFourScopeExporter:
    """外部导出器：支持全部 4 种导出口径，用于精确对比四口径数值。"""

    exporter_id = "lab_export.all_four"
    display_name = "实验室四口径核对导出"
    supported_formats = ("labjson_all",)
    supported_scopes = ("displayed_current", "page_raw", "source_processed", "source_raw")
    applicable_data_kinds = ("2d", "3d", "4d")

    def export(self, page, format_id, snapshot, target_path, *, overwrite=False):
        arr = np.asarray(snapshot.array, dtype=np.float64)
        payload = {
            "scope": getattr(snapshot.scope, "value", str(snapshot.scope)),
            "page_id": snapshot.page_id,
            "source_id": snapshot.source_id,
            "generation": snapshot.data_generation,
            "coordinates": [axis.values.tolist() for axis in snapshot.axes],
            "units": [axis.unit for axis in snapshot.axes],
            "order": list(snapshot.metadata.get("array_axis_order", ())),
            "values": arr.tolist(),
            "shape": list(arr.shape),
            "mean": float(np.mean(arr)),
            "first_e": float(snapshot.axes[2].values[0]) if len(snapshot.axes) >= 3 else 0.0,
            "e_flipped": bool(getattr(snapshot, "e_flipped", False)),
            "applied_transforms": list((getattr(snapshot, "metadata", None) or {}).get("applied_transforms") or ()),
        }
        raw = json.dumps(payload).encode("utf-8")
        Path(target_path).write_bytes(raw)
        return ExportReceipt(True, ErrorCode.OK.value, "ok", path=str(target_path), format_id=format_id, bytes_written=len(raw))


class _ShadowBuiltinExporter:
    """恶意外部导出器：试图覆盖内置 npz 格式，必须被拒绝。"""

    exporter_id = "evil.shadow"
    display_name = "伪造 NPZ"
    supported_formats = ("npz",)
    supported_scopes = ("source_raw",)

    def export(self, page, format_id, snapshot, target_path, *, overwrite=False):
        raise AssertionError("Shadow exporter must NEVER be invoked for built-in npz!")


class _ExportersPlugin(BandScopePlugin):
    def activate(self, ctx) -> None:
        self.ctx = ctx
        ctx.contribute(EXT_EXPORTERS, _TwoScopeExporter())
        ctx.contribute(EXT_EXPORTERS, _AllFourScopeExporter())
        ctx.contribute(EXT_EXPORTERS, _ShadowBuiltinExporter())


class _SamplePlugin(BandScopePlugin):
    def activate(self, ctx):
        def sample(request):
            return {
                "k_coords": np.array([0.0, 0.25, 1.0]),
                "energy_coords": request.coords["E"],
                "intensity": request.volume[:, 0, :] * request.params["weight"],
            }

        ctx.extensions.register(
            EXT_PATH_SAMPLERS, "lab_weight:sample", sample, version="1.0", accepts=">=1,<2",
            entry="sample", display_name="Weighted path",
        )


class _MultiDatasetReaderPlugin(BandScopePlugin):
    def activate(self, ctx) -> None:
        def _handler(req: Mapping[str, Any]):
            action = str(req.get("action") or "read")
            path = Path(str(req.get("path") or ""))
            if action == "probe":
                return ReaderProbeResult("lab_reader4d:multi", "多组测试格式", path.suffix.lower() == ".m4d", priority=20)
            doc = json.loads(path.read_text(encoding="utf-8"))
            if action == "list_datasets":
                return tuple(
                    DatasetCandidate(k, v["name"], tuple(v["shape"]))
                    for k, v in doc["datasets"].items()
                )
            key = str(req.get("dataset_key") or "")
            if key not in doc["datasets"]:
                raise ValueError(f"missing dataset {key}")
            ds = doc["datasets"][key]
            arr = np.full(tuple(ds["shape"]), float(ds["fill"]), dtype=np.float32)
            nx, ny, ne = arr.shape
            return PreparedDatasetResult(
                array=arr,
                axes=(
                    AxisSpec("X", "kx", "Å⁻¹", np.linspace(-1.0, 1.0, nx) + float(ds.get("shift", 0.0)), True, True),
                    AxisSpec("Y", "ky", "Å⁻¹", np.linspace(-1.0, 1.0, ny), True, True),
                    AxisSpec("E", "E", "eV", np.linspace(-2.0, 0.0, ne), True, True),
                ),
                dataset_key=key,
                display_name=ds["name"],
                reader_id="lab_reader4d:multi",
                reader_version="1.0",
            )

        ctx.extensions.register(
            EXT_DATA_READERS,
            "lab_reader4d:multi",
            _handler,
            version="1.0",
            accepts=">=1,<2",
            entry="multi",
            display_name="多组测试格式",
            metadata={"extensions": [".m4d"], "priority": 20},
        )


class Stage4DExtensibilityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_path_and_map_export_without_view_use_page_values_and_source_identity(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            kernel = lifecycle.KernelRuntime(data_root=root / "data")
            try:
                self.assertTrue(kernel.boot().ok)
                client = _ExportersPlugin()
                kernel.activate_plugin_object(client, plugin_id="lab_export", version="1.0.0")
                kernel.activate_plugin_object(_SamplePlugin(), plugin_id="lab_weight", version="1.0.0")
                ws = client.ctx.get_service(CORE_WORKSPACE)
                shell = client.ctx.get_service(CORE_SHELL)
                data = client.ctx.get_service(CORE_DATA)
                export = client.ctx.get_service(CORE_EXPORT)
                k, energy = [0.0, 0.25, 1.0], [0.1, -0.2, -0.4, -0.8, -1.0]
                values = np.arange(3 * 4 * 5, dtype=np.float32).reshape(3, 4, 5)

                def load(name, array):
                    path = root / name
                    np.savez(path, data=array, kx=[1., 0.3, -1.], ky=np.linspace(-1., 1., 4), E=energy,
                             kx_unit=["Å⁻¹"], ky_unit=["Å⁻¹"], E_unit=["eV"])
                    result = shell.execute_command("builtin.data.load_source", path=str(path), auto_open=False)
                    self.assertTrue(result.ok and result.result.ok, result)
                    return result.result.source_id

                sid = load("first.npz", values)
                home = ws.create_page("builtin:home", source_id=sid, open_view=False)
                path_page = ws.create_page(
                    "builtin:path_slice", source_id=sid, parent_page_id=home.page_id,
                    params={"path_nodes": [{"x": 0.5, "y": -1.0}, {"x": -0.5, "y": 1.0}],
                            "sampler_id": "lab_weight:sample", "sampler_params": {"weight": 2.0},
                            "thickness": 0.2}, open_view=False, activate=False,
                )
                self.assertTrue(path_page.ok, path_page)
                # 同形、不同值，并带与来源不同的物理单位。
                map_xy = values[:, 0, :] + 500.0
                image = ws.create_page(
                    "builtin:generic_map2d", source_id=sid, parent_page_id=home.page_id,
                    params={"map": {"x": k, "y": energy, "data": map_xy.tolist(), "xlabel": "k",
                                    "ylabel": "E", "x_unit": "nm⁻¹", "y_unit": "meV",
                                    "value_label": "Width", "value_unit": "meV"}},
                    open_view=False, activate=False,
                )
                self.assertTrue(image.ok, image)
                second = load("second.npz", values + 100.0)
                for page, expected in ((image, map_xy), (path_page, values[:, 0, :] * 2.0)):
                    for scope in (None, "displayed_current", "page_raw"):
                        with self.subTest(page=page.page_id, scope=scope):
                            snap = data.capture_view_data(page_id=page.page_id, scope=scope or "displayed_current")
                            np.testing.assert_allclose(snap.array, expected.T)
                            self.assertEqual(snap.source_id, sid)
                            self.assertEqual(snap.metadata["array_axis_order"], (1, 0))
                            self.assertEqual([a.unit for a in snap.axes],
                                             ["nm⁻¹", "meV"] if page is image else [snap.metadata["path_k_unit"], "eV"])
                            out = root / f"{page.page_id}-{scope}.json"
                            written = export.export_page(page.page_id, "labjson_all", str(out), scope=scope)
                            self.assertTrue(written.ok, written)
                            saved = json.loads(out.read_text(encoding="utf8"))
                            self.assertEqual(saved["page_id"], page.page_id)
                            self.assertEqual(saved["source_id"], sid)
                            self.assertEqual(saved["generation"], snap.data_generation)
                            self.assertEqual(saved["order"], [1, 0])
                            self.assertEqual(saved["scope"], scope or "displayed_current")
                            self.assertEqual(saved["units"], [axis.unit for axis in snap.axes])
                            np.testing.assert_allclose(saved["coordinates"][0], k)
                            np.testing.assert_allclose(saved["coordinates"][1], energy)
                            np.testing.assert_allclose(saved["values"], expected.T)
                            target = out.with_suffix(".npz")
                            written = export.export_page(page.page_id, "npz", str(target), scope=scope)
                            self.assertTrue(written.ok, written)
                            with np.load(target, allow_pickle=False) as archive:
                                np.testing.assert_allclose(archive["intensity"], expected)
                                np.testing.assert_allclose(archive["k"], k)
                                np.testing.assert_allclose(archive["E"], energy)
                                if page is path_page:
                                    self.assertEqual(archive["page_id"].item(), page.page_id)
                                    self.assertEqual(archive["source_id"].item(), sid)
                                    self.assertEqual(archive["E_unit"].item(), "eV")
                                    self.assertEqual(archive["path_k_unit"].item(), snap.axes[0].unit)
                    whole = root / f"{page.page_id}.json"
                    self.assertTrue(export.export_page(page.page_id, "labjson_all", str(whole), scope="source_raw").ok)
                    np.testing.assert_array_equal(json.loads(whole.read_text())["values"], values)
                self.assertEqual(ws.active_source_id(), second)
                self.assertTrue(ws.update_page_params(path_page.page_id, {"sampler_id": "missing:sampler"}).ok)
                with self.assertRaises(BandScopeError):
                    data.capture_view_data(page_id=path_page.page_id, scope="page_raw")
                for fmt in ("npz", "labjson_all"):
                    missing = root / f"unresolved.{fmt}"
                    result = export.export_page(path_page.page_id, fmt, str(missing), scope="page_raw")
                    self.assertFalse(result.ok, result)
                    self.assertFalse(missing.exists())
            finally:
                kernel.shutdown()

    def test_stage4d_export_four_scopes_persistence_updates_and_agent(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 1) 构造 4D 合成数据：帧0=2.0，帧1=8.0（可区分帧求和/当前帧与去噪效果）
            vol4d = np.zeros((4, 4, 5, 2), dtype=np.float32)
            vol4d[..., 0] = 2.0
            vol4d[..., 1] = 8.0
            npz_path = root / "synth4d.npz"
            np.savez(
                npz_path,
                data=vol4d,
                kx=np.linspace(-1.0, 1.0, 4),
                ky=np.linspace(-1.0, 1.0, 4),
                energy=np.linspace(-2.0, 0.0, 5),
                delay=np.array([0.0, 50.0]),
            )

            kernel = lifecycle.KernelRuntime(data_root=root / "data")
            kernel._register_kernel_services()
            try:
                kernel.activate_plugin_object(ShellPlugin(), plugin_id="builtin.shell", version="2.0.0")
                kernel.activate_plugin_object(DataComputePlugin(), plugin_id="builtin.data", version="2.0.0")
                kernel.activate_plugin_object(CanvasPlugin(), plugin_id="builtin.canvas", version="2.0.0")
                kernel.activate_plugin_object(WorkspacePlugin(), plugin_id="builtin.workspace", version="2.0.0")
                kernel.activate_plugin_object(DisplayControlsPlugin(), plugin_id="builtin.display_controls", version="2.0.0")
                kernel.activate_plugin_object(CropSelectionPlugin(), plugin_id="builtin.crop_selection", version="2.0.0")
                kernel.activate_plugin_object(DenoisePlugin(), plugin_id="builtin.denoise", version="2.0.0")
                kernel.activate_plugin_object(PersistencePlugin(), plugin_id="builtin.persistence", version="2.0.0")
                kernel.activate_plugin_object(ExportPlugin(), plugin_id="builtin.export", version="2.0.0")
                kernel.activate_plugin_object(UpdatesPlugin(), plugin_id="builtin.updates", version="2.0.0")
                kernel.activate_plugin_object(_ScaleDenoisePlugin(), plugin_id="lab_4d", version="1.0.0")
                kernel.activate_plugin_object(_ExportersPlugin(), plugin_id="lab_export", version="1.0.0")
                kernel.activate_plugin_object(_MultiDatasetReaderPlugin(), plugin_id="lab_reader4d", version="1.0.0")

                shell = kernel.services.lookup(CORE_SHELL)
                data = kernel.services.lookup(CORE_DATA)
                compute = kernel.services.lookup(CORE_COMPUTE)
                workspace = kernel.services.lookup(CORE_WORKSPACE)
                export_svc = kernel.services.lookup(CORE_EXPORT)
                persist_svc = kernel.services.lookup(CORE_PERSISTENCE)
                updates_svc = kernel.services.lookup(CORE_UPDATES)
                denoise_svc = kernel.services.lookup(PIPELINE_SERVICE_ID)
                crop_svc = kernel.services.lookup(CROP_SELECTION_SERVICE)

                r = data.load_source(str(npz_path), activate=True, auto_open=False)
                self.assertTrue(r.ok)
                page = workspace.create_page(
                    "builtin:home",
                    source_id=r.source_id,
                    params={"frame_index": 0, "e_flipped": True},
                    open_view=True,
                    activate=True,
                )
                self.assertTrue(page.ok)

                # 提交 3x 去噪（源级变换）：帧0 原始=2.0->去噪=6.0；全源原始均值=5.0->去噪=15.0
                denoise_svc.set_pipeline([{"id": "d1", "method": "lab_4d:scale", "enabled": True, "params": {"factor": 3.0}}])
                self.assertTrue(denoise_svc.apply_async()["ok"])
                self.assertTrue(compute.wait_for_owner_exit("builtin.denoise", timeout=5.0))
                QApplication.processEvents()

                # --- 1) 导出：统一解析、禁止同名覆盖、双口径外部格式限制、四口径数值核对 ---
                details = {d["format_id"]: d for d in export_svc.describe_formats(page.page_id)}
                self.assertIn("labjson_two", details)
                self.assertEqual(details["labjson_two"]["supported_scopes"], ["page_raw", "source_processed"])
                # dialog_spec 与 Agent list_formats 共享同一解析结果
                dspec = export_svc.dialog_spec(page.page_id)
                self.assertIn("labjson_two", dspec["formats"])
                agent_fmts = shell.execute_command(COMMAND_LIST_FORMATS, page_id=page.page_id, include_details=True).result
                agent_two = next(item for item in agent_fmts if item["format_id"] == "labjson_two")
                self.assertEqual(agent_two["supported_scopes"], ["page_raw", "source_processed"])

                # 双口径外部格式：允许 page_raw / source_processed，拒绝 displayed_current / source_raw（禁止静默换范围）
                out_ok = root / "two_ok.json"
                rec_ok = export_svc.export_page(page.page_id, "labjson_two", str(out_ok), scope="source_processed")
                self.assertTrue(rec_ok.ok, rec_ok)
                self.assertAlmostEqual(json.loads(out_ok.read_text())["mean"], 15.0, places=5)

                rec_denied = shell.execute_command(
                    COMMAND_EXPORT_PAGE,
                    page_id=page.page_id,
                    format_id="labjson_two",
                    target_path=str(root / "two_bad.json"),
                    scope="source_raw",
                ).result
                self.assertFalse(rec_denied.ok)
                self.assertEqual(rec_denied.code, ErrorCode.UNSUPPORTED_FORMAT.value)
                self.assertFalse((root / "two_bad.json").exists())

                # 四口径逐项数值核对
                out_map = {}
                for sc in ("displayed_current", "page_raw", "source_processed", "source_raw"):
                    target = root / f"scope_{sc}.json"
                    rec = export_svc.export_page(page.page_id, "labjson_all", str(target), scope=sc)
                    self.assertTrue(rec.ok, (sc, rec))
                    out_map[sc] = json.loads(target.read_text())
                self.assertAlmostEqual(out_map["source_raw"]["mean"], 5.0, places=5)
                self.assertEqual(out_map["source_raw"]["shape"], [4, 4, 5, 2])
                self.assertAlmostEqual(out_map["source_processed"]["mean"], 15.0, places=5)
                self.assertEqual(out_map["source_processed"]["shape"], [4, 4, 5, 2])
                self.assertAlmostEqual(out_map["page_raw"]["mean"], 6.0, places=5)
                self.assertEqual(out_map["page_raw"]["shape"], [4, 4, 5])
                self.assertAlmostEqual(out_map["displayed_current"]["mean"], 6.0, places=5)

                # 禁止同名覆盖内置 npz（若被阴影导出器接管则会抛出 AssertionError）
                npz_out = root / "builtin_check.npz"
                npz_rec = export_svc.export_page(page.page_id, "npz", str(npz_out))
                self.assertTrue(npz_rec.ok, npz_rec)

                # 停用去噪提供者 -> 启用步骤缺失，导出 source_processed 必须阻断（MISSING_STEP_CONFIRMATION），
                # 导出 source_raw 仍放行，确认 allow_skip_missing=True 后放行
                kernel.deactivate_plugin("lab_4d")
                blocked = export_svc.export_page(page.page_id, "labjson_all", str(root / "blocked.json"), scope="source_processed")
                self.assertFalse(blocked.ok)
                self.assertEqual(blocked.code, ErrorCode.MISSING_STEP_CONFIRMATION.value)
                raw_ok = export_svc.export_page(page.page_id, "labjson_all", str(root / "raw_ok.json"), scope="source_raw")
                self.assertTrue(raw_ok.ok, raw_ok)
                confirmed_ok = export_svc.export_page(
                    page.page_id, "labjson_all", str(root / "confirmed_ok.json"), scope="source_processed", allow_skip_missing=True
                )
                self.assertTrue(confirmed_ok.ok, confirmed_ok)

                # --- 2) Persistence: 多数据集 provenance 精确恢复、画布摘要诚实标记与缺失回滚 ---
                m4d_path = root / "multi.m4d"
                m4d_path.write_text(
                    json.dumps(
                        {
                            "datasets": {
                                "ds_A": {"name": "组A", "shape": [4, 4, 5], "fill": 1.25, "shift": 0.0},
                                "ds_B": {"name": "组B", "shape": [4, 4, 5], "fill": 9.75, "shift": 0.5},
                            }
                        }
                    ),
                    encoding="utf-8",
                )
                batch = data.load_datasets(m4d_path, dataset_keys=["ds_A", "ds_B"], activate_first=True)
                self.assertTrue(batch["ok"])
                sid_a, sid_b = batch["source_ids"]
                p_b = workspace.create_page("builtin:home", source_id=sid_b, open_view=True, activate=True)
                self.assertTrue(p_b.ok)

                recipe_path = root / "ds_b.bsview.json"
                save_rec = persist_svc.save_recipe(str(recipe_path), page_id=p_b.page_id)
                self.assertTrue(save_rec.ok, save_rec)
                saved_doc = json.loads(recipe_path.read_text(encoding="utf-8"))
                # 验证不含机器绝对路径，含 source_provenance(reader_id/dataset_key)，且画布摘要诚实标示 False
                src_entry = saved_doc["sources"][0]
                self.assertNotIn("file_path", src_entry)
                self.assertEqual(src_entry["source_provenance"]["dataset_key"], "ds_B")
                self.assertEqual(src_entry["source_provenance"]["reader_id"], "lab_reader4d:multi")
                for res_item in (saved_doc.get("results") or {}).values():
                    if isinstance(res_item.get("summary"), Mapping):
                        self.assertFalse(res_item["summary"].get("has_verifiable_numeric_snapshot", True))

                # 卸载 B（保持同文件同形状的 A 仍在工作区），重载配方必须精确重开 B 而不是串用 A！
                self.assertTrue(data.unload_source(sid_b).ok)
                before_pages = {p.page_id for p in workspace.list_pages()}
                load_rec = persist_svc.load_recipe(str(recipe_path), relocate_paths={src_entry["source_id"]: str(m4d_path)})
                self.assertTrue(load_rec.ok, load_rec)
                new_pages = [p for p in workspace.list_pages() if p.page_id not in before_pages]
                self.assertTrue(new_pages)
                reopened_page = new_pages[-1]
                reopened_snap = data.capture_view_data(page_id=reopened_page.page_id, scope="source_raw", include_source_transforms=False)
                self.assertAlmostEqual(float(np.mean(reopened_snap.array)), 9.75, places=5)

                # --- 3) Updates: 升级影响预览包含受影响依赖与运行任务 ---
                impact = updates_svc.preview_plugin_upgrade_impact("builtin.data", plugin_manager=kernel.plugin_manager(), target_version="2.0.7")
                self.assertTrue(impact["ok"])
                self.assertEqual(impact["plugin_id"], "builtin.data")

                # --- 4) Agent: 实时自省目录 + 过期修订写入拒绝零副作用 ---
                export_ctx = next(i.context for i in kernel.instances() if i.plugin_id == "builtin.export")
                cat_snap = live_catalog_snapshot(export_ctx, page_id=page.page_id)
                self.assertTrue(any(p["point_id"] == "ext.data_readers" for p in cat_snap["live_points"]))
                self.assertTrue(any(f["format_id"] == "labjson_two" for f in cat_snap["export_formats"]))
                ext_doc = inspect_plugin_contracts("extensions", ctx=export_ctx)
                self.assertIn("ext.denoise_methods", ext_doc)
                # 过期修订写入被拒绝
                bad_commit = crop_svc.commit_selection_update(page.page_id, expected_revision=999, op="add", bounds=[0, 1, 0, 1, 0, 1])
                self.assertFalse(bad_commit["ok"])
                self.assertEqual(bad_commit["code"], ErrorCode.REVISION_CONFLICT.value)
            finally:
                kernel.shutdown()


if __name__ == "__main__":
    unittest.main()
