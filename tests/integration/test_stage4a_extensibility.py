# -*- coding: utf-8 -*-
"""阶段 4A 联合验收：shell 命令清理、workspace 页面语义、data 多数据集读取器与 provenance 复现、canvas 视口快照。"""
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
from PyQt5.QtWidgets import QApplication, QWidget

from bandscope.builtin.canvas.entry import CanvasPlugin
from bandscope.builtin.canvas.state_facade import CANVAS_STATE_SERVICE
from bandscope.builtin.data.entry import DataComputePlugin
from bandscope.builtin.display_controls.entry import DisplayControlsPlugin
from bandscope.builtin.persistence.entry import PersistencePlugin
from bandscope.builtin.shell.entry import ShellPlugin
from bandscope.builtin.workspace.entry import WorkspacePlugin
from bandscope.contracts.canvas import PageCapabilitySpec
from bandscope.contracts.data import AxisSpec, DatasetCandidate, PreparedDatasetResult, ReaderProbeResult
from bandscope.contracts.errors import ErrorCode
from bandscope.contracts.plugin import BandScopePlugin
from bandscope.contracts.services import (
    CORE_CANVAS,
    CORE_DATA,
    CORE_SHELL,
    CORE_WORKSPACE,
    EXT_DATA_READERS,
    EXT_PAGE_TYPES,
)
from bandscope.kernel import lifecycle


class _MultiDatasetReaderPlugin(BandScopePlugin):
    """第三方数据读取器：从同一 .labjson 文件中枚举并读取多组同形异值数据集。"""

    def __init__(self, *, reverse_order: bool = False, drop_keys=()) -> None:
        self.reverse_order = reverse_order
        self.drop_keys = set(drop_keys)

    def activate(self, ctx) -> None:
        self.ctx = ctx

        def _handler(req: Mapping[str, Any]):
            action = str(req.get("action") or "read")
            path = Path(str(req.get("path") or ""))
            if action == "probe":
                ok = path.suffix.lower() == ".labjson" and path.is_file()
                return ReaderProbeResult("lab_reader:multi", "实验室多组数据", ok, priority=20)
            payload = json.loads(path.read_text(encoding="utf-8"))
            keys = [k for k in payload["datasets"].keys() if k not in self.drop_keys]
            if self.reverse_order:
                keys = list(reversed(keys))
            if action == "list_datasets":
                return tuple(
                    DatasetCandidate(
                        dataset_key=k,
                        display_name=payload["datasets"][k]["name"],
                        shape=tuple(payload["datasets"][k]["shape"]),
                    )
                    for k in keys
                )
            key = str(req.get("dataset_key") or "")
            if key not in payload["datasets"] or key in self.drop_keys:
                raise ValueError(f"文件中不存在数据集 {key}")
            ds = payload["datasets"][key]
            if ds.get("corrupt"):
                raise ValueError(f"数据集 {key} 损坏")
            arr = np.full(tuple(ds["shape"]), float(ds["fill"]), dtype=np.float32)
            if "plane" in ds:
                gain = float(req["params"]["gain"])
                arr[:] = np.asarray(ds["plane"], dtype=np.float32)[..., None] * gain
            nx, ny, ne = arr.shape
            axes = (
                AxisSpec("X", "kx", "Å⁻¹", np.linspace(-1.0, 1.0, nx) + float(ds.get("x_shift", 0.0)), True, True),
                AxisSpec("Y", "ky", "Å⁻¹", np.linspace(-1.0, 1.0, ny), True, True),
                AxisSpec("E", "E", "eV", np.linspace(-2.0, 0.0, ne), True, True),
            )
            return PreparedDatasetResult(
                array=arr,
                axes=axes,
                dataset_key=key,
                display_name=ds["name"],
                reader_id="lab_reader:multi",
                reader_version="1.0",
            )

        ctx.extensions.register(
            EXT_DATA_READERS,
            "lab_reader:multi",
            _handler,
            version="1.0",
            accepts=">=1,<2",
            entry="multi",
            display_name="实验室多组数据",
            metadata={"extensions": [".labjson"], "priority": 20},
        )


class _ExternalPagePlugin(BandScopePlugin):
    """第三方页型 + 业务命令，验证页面语义发现与停用后命令/快捷键同步移除。"""

    def activate(self, ctx) -> None:
        self.called = 0
        shell = ctx.get_service(CORE_SHELL, required=False)
        if shell is not None:
            ctx.track(
                shell.register_command(
                    "lab_ext:measure",
                    "外部测量命令",
                    self._run_cmd,
                    shortcut="Ctrl+Shift+M",
                    description="第三方测试命令",
                )
            )

        class _Provider:
            page_kind = "lab_ext:custom_map"
            display_name = "外部二维谱图"
            requires_source = True
            can_duplicate = True
            surface_kind = "custom_widget"
            export_formats = ("npz",)

            def page_capabilities(self, _page):
                return PageCapabilitySpec(
                    data_kinds=("2d",),
                    axis_roles=("x", "y", "e"),
                    supports_selection=True,
                    export_scopes=("displayed_current", "page_raw", "source_processed", "source_raw"),
                    allow_external_exporters=True,
                )

            def create_initial_params(self, init_args, _ctx):
                return dict(init_args or {})

            def compute_render_model(self, page, data, cancel):
                return {"page_id": page.page_id}

            def create_view_controller(self, view_id, page, parent_widget, _ctx):
                w = QWidget(parent_widget)

                class _Ctrl:
                    def widget(self):
                        return w

                    def export_view_state(self):
                        return {}

                    def restore_view_state(self, _s):
                        pass

                    def dispose(self):
                        w.deleteLater()

                return _Ctrl()

            def serialize_page(self, page):
                return dict(page.provenance.get("params") or {})

            def deserialize_page(self, payload, _schema_version):
                return dict(payload or {})

            def export_payload(self, _page, _fmt, _data):
                return None

        ctx.contribute(EXT_PAGE_TYPES, _Provider())

    def _run_cmd(self):
        self.called += 1
        return self.called


class Stage4AExtensibilityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def _make_lab_file(self, path: Path) -> Path:
        doc = {
            "datasets": {
                "scan_A": {"name": "扫描 A", "shape": [4, 4, 5], "fill": 1.5, "x_shift": 0.0},
                "scan_B": {"name": "扫描 B", "shape": [4, 4, 5], "fill": 7.25, "x_shift": 0.5},
                "scan_BAD": {"name": "损坏组", "shape": [4, 4, 5], "fill": 0.0, "corrupt": True},
            }
        }
        path.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
        return path

    def test_reader_parameters_survive_warm_and_clean_recipe_restore(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "same.labjson"
            plane = [[1, 2], [10, 20]]
            path.write_text(json.dumps({"datasets": {"A": {
                "name": "A", "shape": [2, 2, 3], "fill": 0, "plane": plane,
            }}}), encoding="utf-8")
            recipes = {}
            for mode in ("warm", "clean"):
                kernel = lifecycle.KernelRuntime(data_root=root / mode)
                kernel._register_kernel_services()
                try:
                    reader = _MultiDatasetReaderPlugin()
                    for ident, plugin in (
                        ("builtin.shell", ShellPlugin()), ("builtin.data", DataComputePlugin()),
                        ("builtin.canvas", CanvasPlugin()), ("builtin.workspace", WorkspacePlugin()),
                        ("builtin.display_controls", DisplayControlsPlugin()),
                        ("builtin.persistence", PersistencePlugin()), ("lab_reader", reader),
                    ):
                        kernel.activate_plugin_object(plugin, plugin_id=ident, version="2.0.0")
                    data = reader.ctx.get_service(CORE_DATA)
                    workspace = reader.ctx.get_service(CORE_WORKSPACE)
                    persistence = reader.ctx.get_service("core.persistence")
                    if mode == "warm":
                        for gain in (1, 2):
                            batch = data.load_datasets(path, dataset_keys=["A"], reader_params={"gain": gain})
                            self.assertTrue(batch["ok"], batch)
                            sid, = batch["source_ids"]
                            page = workspace.create_page("builtin:home", source_id=sid, open_view=False)
                            self.assertTrue(page.ok, page)
                            recipes[gain] = str(root / f"gain-{gain}.bsview.json")
                            saved = persistence.save_recipe(recipes[gain], page_id=page.page_id)
                            self.assertTrue(saved.ok, saved)
                            self.assertEqual(data.source_provenance(sid)["reader_params"], {"gain": gain})
                    else:
                        self.assertFalse(workspace.list_sources())
                    for gain in (2, 1):
                        with self.subTest(mode=mode, gain=gain):
                            before = {p.page_id for p in workspace.list_pages()}
                            restored = persistence.load_recipe(recipes[gain])
                            self.assertTrue(restored.ok, restored)
                            new_page, = [p for p in workspace.list_pages() if p.page_id not in before]
                            actual = data.capture_view_data(page_id=new_page.page_id, scope="source_raw",
                                                            include_source_transforms=False)
                            self.assertAlmostEqual(float(actual.array.mean()), 8.25 * gain)
                            expected = np.repeat(np.asarray(plane)[..., None] * gain, 3, axis=2)
                            np.testing.assert_array_equal(actual.array, expected)
                            prov = data.source_provenance(new_page.source_id)
                            self.assertEqual(prov["reader_params"], {"gain": gain})
                            self.assertEqual(prov["reader_version"], "1.0")
                            self.assertEqual(data.reopen_source_from_provenance(prov).source_id, new_page.source_id)
                    self.assertEqual(len(workspace.list_sources()), 2)
                finally:
                    kernel.shutdown()

    def test_stage4a_shell_workspace_data_multi_dataset_and_canvas_snapshot(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_file = self._make_lab_file(root / "sample.labjson")
            kernel = lifecycle.KernelRuntime(data_root=root / "data")
            kernel._register_kernel_services()
            try:
                shell_plugin = ShellPlugin()
                data_plugin = DataComputePlugin()
                canvas_plugin = CanvasPlugin()
                ws_plugin = WorkspacePlugin()
                kernel.activate_plugin_object(shell_plugin, plugin_id="builtin.shell", version="2.0.0")
                kernel.activate_plugin_object(data_plugin, plugin_id="builtin.data", version="2.0.0")
                kernel.activate_plugin_object(canvas_plugin, plugin_id="builtin.canvas", version="2.0.0")
                kernel.activate_plugin_object(ws_plugin, plugin_id="builtin.workspace", version="2.0.0")

                reader = _MultiDatasetReaderPlugin()
                ext_page = _ExternalPagePlugin()
                kernel.activate_plugin_object(reader, plugin_id="lab_reader", version="1.0.0")
                kernel.activate_plugin_object(ext_page, plugin_id="lab_ext", version="1.0.0")

                shell = kernel.services.lookup(CORE_SHELL)
                data = kernel.services.lookup(CORE_DATA)
                workspace = kernel.services.lookup(CORE_WORKSPACE)
                canvas_state = kernel.services.lookup(CANVAS_STATE_SERVICE)

                # 1) Shell: 公开命令查询、执行与停用清理
                cmd_ids = [c["command_id"] for c in shell.list_commands()]
                self.assertIn("lab_ext:measure", cmd_ids)
                self.assertEqual(shell.execute_command("lab_ext:measure").result, 1)

                # 2) Data: 文件过滤器含新后缀；单文件多选同形异值 A、B 与失败组逐组报告
                self.assertIn("*.labjson", data.file_dialog_filters())
                batch = data.load_datasets(
                    data_file,
                    dataset_keys=["scan_A", "scan_BAD", "scan_B"],
                    activate_first=True,
                )
                self.assertTrue(batch["partial"])
                self.assertEqual(len(batch["source_ids"]), 2)
                src_a_id, src_b_id = batch["source_ids"]
                # 仅聚焦首个成功源 A
                self.assertEqual(batch["focused_source_id"], src_a_id)
                self.assertEqual(data.active_source_id(), src_a_id)

                # 验证 A 与 B 数值与轴独立且不串用
                snap_a = data.capture_view_data(page_id=None, scope="source_raw")
                self.assertAlmostEqual(float(np.mean(snap_a.array)), 1.5, places=5)
                prov_a = data.source_provenance(src_a_id)
                prov_b = data.source_provenance(src_b_id)
                self.assertEqual(prov_a["dataset_key"], "scan_A")
                self.assertEqual(prov_b["dataset_key"], "scan_B")

                # 3) Workspace: 为 A 和 B 各建一张外部页并检查页面语义与视口快照
                p_a = workspace.create_page("lab_ext:custom_map", source_id=src_a_id, open_view=True, activate=True)
                p_b = workspace.create_page("lab_ext:custom_map", source_id=src_b_id, open_view=True, activate=False)
                self.assertTrue(p_a.ok and p_b.ok)
                sem_a = workspace.describe_page_semantics(p_a.page_id)
                self.assertEqual(sem_a["page_kind"], "lab_ext:custom_map")
                self.assertEqual(sem_a["data_kinds"], ["2d"])
                self.assertTrue(sem_a["supports_selection"])
                self.assertEqual(sem_a["missing_axes"], [])

                # 4) Canvas: 只读视口快照
                vsnap = canvas_state.viewport_snapshot(p_a.view_id)
                self.assertIsNotNone(vsnap)
                self.assertEqual(vsnap["page_id"], p_a.page_id)

                # 5) 单独关闭 A 不影响 B；改变枚举顺序后按 provenance 恢复 A、B 仍精确对应
                self.assertTrue(data.unload_source(src_a_id).ok)
                self.assertEqual(data.active_source_id(), src_b_id)
                kernel.reload_plugin("lab_reader", plugin=_MultiDatasetReaderPlugin(reverse_order=True))
                reopened_b = data.reopen_source_from_provenance(prov_b)
                self.assertTrue(reopened_b.ok)
                self.assertEqual(reopened_b.source_id, src_b_id)  # 复用已打开且校验通过的 B
                reopened_a = data.reopen_source_from_provenance(prov_a, activate=True)
                self.assertTrue(reopened_a.ok)
                self.assertNotEqual(reopened_a.source_id, src_b_id)
                p_a2 = workspace.create_page("lab_ext:custom_map", source_id=reopened_a.source_id, open_view=False, activate=False)
                self.assertTrue(p_a2.ok)
                snap_a2 = data.capture_view_data(page_id=p_a2.page_id, scope="source_raw")
                self.assertAlmostEqual(float(np.mean(snap_a2.array)), 1.5, places=5)

                # 若原来的 B 已不存在，绝不能自动改用同形的 A
                self.assertTrue(data.unload_source(src_b_id).ok)
                kernel.reload_plugin("lab_reader", plugin=_MultiDatasetReaderPlugin(drop_keys=("scan_B",)))
                missing_b = data.reopen_source_from_provenance(prov_b)
                self.assertFalse(missing_b.ok)

                # 6) 停用 lab_ext 后命令与快捷键同步消失，重复启用无重复项
                kernel.deactivate_plugin("lab_ext")
                self.assertIsNone(shell.describe_command("lab_ext:measure"))
                self.assertFalse(shell.execute_command("lab_ext:measure").ok)
                kernel.activate_plugin_object(_ExternalPagePlugin(), plugin_id="lab_ext", version="1.0.0")
                matches = [c for c in shell.list_commands() if c["command_id"] == "lab_ext:measure"]
                self.assertEqual(len(matches), 1)
            finally:
                kernel.shutdown()


if __name__ == "__main__":
    unittest.main()
