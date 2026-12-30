# -*- coding: utf-8 -*-
"""阶段 4B 联合验收：具名色带与冻结快照、选区修订号与预览/提交分离、局部增强锁定与独立创建、去噪多源单次应用。"""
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

from bandscope.builtin.canvas.entry import CanvasPlugin
from bandscope.builtin.crop_selection.entry import CropSelectionPlugin
from bandscope.builtin.crop_selection.service import (
    CROP_SELECTION_SERVICE,
    EVENT_SELECTION_COMMITTED,
    EVENT_SELECTION_PREVIEW_CHANGED,
)
from bandscope.builtin.data.entry import DataComputePlugin
from bandscope.builtin.denoise.entry import DenoisePlugin, PIPELINE_SERVICE_ID
from bandscope.builtin.display_controls.colormap_selector import OutputColormapSelector
from bandscope.builtin.display_controls.entry import DisplayControlsPlugin, STATE_SERVICE_ID
from bandscope.builtin.local_enhancement.entry import LocalEnhancementPlugin
from bandscope.builtin.local_enhancement.service import (
    EVENT_REGIONS_CHANGED,
    LOCAL_ENHANCEMENT_SERVICE,
)
from bandscope.builtin.shell.entry import ShellPlugin
from bandscope.builtin.workspace.entry import WorkspacePlugin
from bandscope.contracts.errors import ErrorCode
from bandscope.contracts.params import ParameterFieldSpec, ParameterSchema
from bandscope.contracts.plugin import BandScopePlugin
from bandscope.contracts.services import (
    CORE_COMPUTE,
    CORE_DATA,
    CORE_WORKSPACE,
    EXT_COLORMAPS,
    EXT_DENOISE_METHODS,
)
from bandscope.kernel import lifecycle
from bandscope.rendering.color_mapping import LeveledColormap, clear_custom_colormaps, get_colormap


class _CustomColormapPlugin(BandScopePlugin):
    """第三方具名色带贡献（带 LUT 采样与 under/over/bad 特殊值颜色）。"""

    def activate(self, ctx) -> None:
        lut = [
            [0.05, 0.10, 0.80, 1.0],
            [0.50, 0.50, 0.50, 1.0],
            [0.95, 0.20, 0.05, 1.0],
        ]

        def _describe(_req=None):
            return {
                "name": "lab_cmap:ice_fire",
                "display_name": "冰火实验室色带",
                "lut": lut,
                "under": [0.0, 0.0, 0.2, 1.0],
                "over": [1.0, 1.0, 0.0, 1.0],
                "bad": [0.2, 0.9, 0.2, 1.0],
                "version": "1.0",
            }

        ctx.extensions.register(
            EXT_COLORMAPS,
            "lab_cmap:ice_fire",
            _describe,
            version="1.0",
            accepts=">=1,<2",
            entry="ice_fire",
            display_name="冰火实验室色带",
        )


class _ScaleDenoisePlugin(BandScopePlugin):
    """测试去噪插件：对输入乘以固定倍数以便精确核对单次应用。"""

    def activate(self, ctx) -> None:
        # 与去噪贡献同一外部身份，通过普通服务代理验证跨插件复用。
        self.crop = ctx.get_service(CROP_SELECTION_SERVICE)
        self.enhancement = ctx.get_service(LOCAL_ENHANCEMENT_SERVICE)

        def _run(req):
            factor = float(req.params.get("factor", 2.0))
            return np.asarray(req.array, dtype=np.float32) * factor

        schema = ParameterSchema(
            fields=(ParameterFieldSpec(key="factor", label="倍率", kind="float", default=2.0),),
        )
        ctx.extensions.register(
            EXT_DENOISE_METHODS,
            "lab_denoise:scale",
            _run,
            version="1.0",
            accepts=">=1,<2",
            entry="scale",
            display_name="倍率缩放",
            metadata={"schema": schema},
        )


class Stage4BExtensibilityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def tearDown(self):
        clear_custom_colormaps(include_frozen=True)

    @staticmethod
    def _save_npz(path: Path, fill: float) -> Path:
        data = np.full((6, 6, 8), float(fill), dtype=np.float32)
        np.savez(
            path,
            data=data,
            kx=np.linspace(-1.0, 1.0, 6),
            ky=np.linspace(-2.0, 2.0, 6),
            energy=np.linspace(-3.0, 0.0, 8),
        )
        return path

    def test_stage4b_display_crop_enhancement_and_denoise(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            f1 = self._save_npz(root / "src1.npz", 3.0)
            f2 = self._save_npz(root / "src2.npz", 10.0)
            kernel = lifecycle.KernelRuntime(data_root=root / "data")
            kernel._register_kernel_services()
            try:
                kernel.activate_plugin_object(ShellPlugin(), plugin_id="builtin.shell", version="2.0.0")
                kernel.activate_plugin_object(DataComputePlugin(), plugin_id="builtin.data", version="2.0.0")
                kernel.activate_plugin_object(CanvasPlugin(), plugin_id="builtin.canvas", version="2.0.0")
                kernel.activate_plugin_object(WorkspacePlugin(), plugin_id="builtin.workspace", version="2.0.0")
                kernel.activate_plugin_object(DisplayControlsPlugin(), plugin_id="builtin.display_controls", version="2.0.0")
                kernel.activate_plugin_object(CropSelectionPlugin(), plugin_id="builtin.crop_selection", version="2.0.0")
                kernel.activate_plugin_object(LocalEnhancementPlugin(), plugin_id="builtin.local_enhancement", version="2.0.0")
                kernel.activate_plugin_object(DenoisePlugin(), plugin_id="builtin.denoise", version="2.0.0")
                kernel.activate_plugin_object(_CustomColormapPlugin(), plugin_id="lab_cmap", version="1.0.0")
                consumer = _ScaleDenoisePlugin()
                kernel.activate_plugin_object(consumer, plugin_id="lab_denoise", version="1.0.0")

                data = kernel.services.lookup(CORE_DATA)
                workspace = kernel.services.lookup(CORE_WORKSPACE)
                display = kernel.services.lookup(STATE_SERVICE_ID)
                crop_svc = consumer.crop
                enh_svc = consumer.enhancement
                denoise_svc = kernel.services.lookup(PIPELINE_SERVICE_ID)

                r1 = data.load_source(str(f1), activate=True, auto_open=False)
                r2 = data.load_source(str(f2), activate=False, auto_open=False)
                self.assertTrue(r1.ok and r2.ok)
                p1 = workspace.create_page("builtin:home", source_id=r1.source_id, open_view=True, activate=True)
                p2 = workspace.create_page("builtin:home", source_id=r2.source_id, open_view=False, activate=False)
                self.assertTrue(p1.ok and p2.ok)

                # --- 1) display_controls: 具名色带、一致性、按页样式提交与提供者缺失冻结快照 ---
                cmap_names = [item["name"] for item in display.list_colormaps()]
                self.assertIn("lab_cmap:ice_fire", cmap_names)
                selector = OutputColormapSelector()
                self.assertIn("lab_cmap:ice_fire", selector.options())
                self.assertTrue(selector.set_colormap("lab_cmap:ice_fire"))

                cmap_obj = get_colormap("lab_cmap:ice_fire")
                leveled = LeveledColormap("lab_cmap:ice_fire", {"gamma_power": 1.0, "colormap_start": 0.0, "colormap_end": 1.0})
                np.testing.assert_allclose(leveled(0.0), cmap_obj(0.0), atol=1e-6)
                np.testing.assert_allclose(leveled(1.0), cmap_obj(1.0), atol=1e-6)
                np.testing.assert_allclose(leveled(np.nan), [0.2, 0.9, 0.2, 1.0], atol=1e-6)
                np.testing.assert_allclose(leveled(-0.5), [0.0, 0.0, 0.2, 1.0], atol=1e-6)
                np.testing.assert_allclose(leveled(1.5), [1.0, 1.0, 0.0, 1.0], atol=1e-6)

                committed_style = display.commit_page_display_style(p1.page_id, {"colormap": "lab_cmap:ice_fire"})
                self.assertEqual(committed_style["colormap"], "lab_cmap:ice_fire")
                frozen_snap = committed_style["colormap_snapshot"]
                self.assertIsNotNone(frozen_snap)

                # 停用色带提供者后，载入保存的快照仍能精确渲染原颜色
                kernel.deactivate_plugin("lab_cmap")
                self.assertNotIn("lab_cmap:ice_fire", [item["name"] for item in display.list_colormaps()])
                self.assertTrue(display.restore_colormap_snapshot(frozen_snap))
                recovered_cmap = get_colormap("lab_cmap:ice_fire")
                np.testing.assert_allclose(recovered_cmap(1.0), [0.95, 0.20, 0.05, 1.0], atol=1e-6)
                np.testing.assert_allclose(recovered_cmap(np.nan), [0.2, 0.9, 0.2, 1.0], atol=1e-6)

                # --- 2) crop_selection: 快照、预览/提交事件分离、旧修订冲突拒绝与坐标换算 ---
                preview_events: List[Dict[str, Any]] = []
                commit_events: List[Dict[str, Any]] = []
                kernel.events.subscribe(EVENT_SELECTION_PREVIEW_CHANGED, lambda payload: preview_events.append(dict(payload)))
                kernel.events.subscribe(EVENT_SELECTION_COMMITTED, lambda payload: commit_events.append(dict(payload)))

                snap0 = crop_svc.get_selection_snapshot(p1.page_id, view_id=p1.view_id)
                rev0 = snap0["revision"]
                self.assertEqual(snap0["entries"], [])

                # 预览不改正式选区也不升修订
                prev = crop_svc.preview_selection(p1.page_id, [-0.5, 0.5, -1.0, 1.0, -2.0, -1.0], view_id=p1.view_id)
                self.assertTrue(prev["ok"])
                self.assertEqual(len(preview_events), 1)
                self.assertEqual(len(commit_events), 0)
                self.assertEqual(crop_svc.get_selection_snapshot(p1.page_id)["revision"], rev0)

                # 正常提交递增修订并广播 committed
                c1 = crop_svc.commit_selection_update(
                    p1.page_id,
                    expected_revision=rev0,
                    op="add",
                    bounds=[-0.5, 0.5, -1.0, 1.0, -2.0, -1.0],
                    name="ROI_1",
                    view_id=p1.view_id,
                )
                self.assertTrue(c1["ok"], c1)
                rev1 = c1["revision"]
                self.assertGreater(rev1, rev0)
                self.assertEqual(len(commit_events), 1)

                # 旧修订写入被明确拒绝且零副作用
                stale = crop_svc.commit_selection_update(
                    p1.page_id,
                    expected_revision=rev0,
                    op="add",
                    bounds=[0.0, 0.5, 0.0, 1.0, -1.0, 0.0],
                    view_id=p1.view_id,
                )
                self.assertFalse(stale["ok"])
                self.assertEqual(stale["code"], ErrorCode.REVISION_CONFLICT.value)
                snap1 = crop_svc.get_selection_snapshot(p1.page_id, view_id=p1.view_id, include_mask=True)
                self.assertEqual(len(snap1["entries"]), 1)
                self.assertIsNotNone(snap1["mask"])
                self.assertEqual(snap1["mask"].shape, (6, 6, 8))
                self.assertTrue(bool(np.any(snap1["mask"])))

                # --- 3) local_enhancement: 从选区显式创建解耦 + 锁定区域受保护 ---
                region_events: List[Dict[str, Any]] = []
                kernel.events.subscribe(EVENT_REGIONS_CHANGED, lambda payload: region_events.append(dict(payload)))

                created1 = enh_svc.create_region_from_selection(p1.page_id, name="来自选区1")
                self.assertTrue(created1["ok"], created1)
                reg1_id = created1["region"]["region_id"]
                reg1_orig_bounds = list(created1["region"]["bounds"])

                # 后续修改选区，绝不连带修改已创建的增强区域
                c2 = crop_svc.commit_selection_update(
                    p1.page_id,
                    expected_revision=rev1,
                    op="update",
                    selection_id=snap1["active_id"],
                    bounds=[-0.9, -0.2, -1.8, -0.5, -2.8, -2.0],
                    view_id=p1.view_id,
                )
                self.assertTrue(c2["ok"], c2)
                after_sel_change = enh_svc.get_regions_snapshot(p1.page_id)
                reg1_now = next(r for r in after_sel_change["regions"] if r["region_id"] == reg1_id)
                self.assertEqual(list(reg1_now["bounds"]), reg1_orig_bounds)

                # 新建第二个区域，锁定第一个后批量修改：锁定项保持原样，未锁定项更新成功
                created2 = enh_svc.create_region_from_selection(
                    p1.page_id, bounds=[0.1, 0.8, 0.2, 1.5, -1.5, -0.5], name="未锁区域"
                )
                self.assertTrue(created2["ok"])
                reg2_id = created2["region"]["region_id"]
                self.assertTrue(enh_svc.set_region_lock(p1.page_id, region_id=reg1_id, locked=True)["ok"])

                batch = enh_svc.batch_update_regions(
                    p1.page_id,
                    [
                        {"region_id": reg1_id, "name": "不应被改名", "colormap": "viridis"},
                        {"region_id": reg2_id, "name": "已改名", "colormap": "plasma"},
                    ],
                    respect_locks=True,
                )
                self.assertTrue(batch["ok"])
                self.assertEqual(batch["updated_ids"], [reg2_id])
                self.assertEqual(batch["skipped_locked_ids"], [reg1_id])
                final_regs = {r["region_id"]: r for r in enh_svc.get_regions_snapshot(p1.page_id)["regions"]}
                self.assertEqual(final_regs[reg1_id]["name"], "来自选区1")
                self.assertEqual(final_regs[reg2_id]["name"], "已改名")
                self.assertEqual(final_regs[reg2_id]["colormap"], "plasma")

                # --- 4) denoise: 多源切换与源级变换仅应用一次 ---
                compute = kernel.services.lookup(CORE_COMPUTE)
                denoise_svc.set_pipeline(
                    [{"id": "n1", "method": "lab_denoise:scale", "enabled": True, "params": {"factor": 3.0}}]
                )
                apply_res = denoise_svc.apply_async()
                self.assertTrue(apply_res["ok"], apply_res)
                self.assertTrue(compute.wait_for_owner_exit("builtin.denoise", timeout=5.0))
                QApplication.processEvents()
                # 对 src1 抓取 processed 应为 3.0 * 3.0 = 9.0（只应用一次！），raw 仍为 3.0
                s1_proc = data.capture_view_data(page_id=p1.page_id, scope="source_raw", include_source_transforms=True)
                s1_raw = data.capture_view_data(page_id=p1.page_id, scope="source_raw", include_source_transforms=False)
                self.assertAlmostEqual(float(np.mean(s1_proc.array)), 9.0, places=5)
                self.assertAlmostEqual(float(np.mean(s1_raw.array)), 3.0, places=5)
                # 切到 src2 不受 src1 去噪污染
                s2_proc = data.capture_view_data(page_id=p2.page_id, scope="source_raw", include_source_transforms=True)
                self.assertAlmostEqual(float(np.mean(s2_proc.array)), 10.0, places=5)
            finally:
                kernel.shutdown()


if __name__ == "__main__":
    unittest.main()
