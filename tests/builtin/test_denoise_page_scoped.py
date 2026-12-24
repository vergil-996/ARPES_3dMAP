# -*- coding: utf-8 -*-
"""页面级去噪流水线、1D/2D/3D/4D 维度过滤、虚线分隔、祖先锁定与级联同步端到端测试。"""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("MPLBACKEND", "Agg")

import numpy as np
from PyQt5.QtCore import Qt

from bandscope.builtin.denoise.pipeline import PIPELINE_SERVICE_ID
from bandscope.builtin.denoise.pipeline_widget import DenoisePipelineWidget
from bandscope.builtin.denoise.widgets import DenoiseCard
from bandscope.contracts.services import (
    CORE_CANVAS,
    CORE_DATA,
    CORE_PERSISTENCE,
    CORE_SHELL,
    CORE_WORKSPACE,
)
from bandscope.kernel.lifecycle import KernelRuntime
from bandscope.processing import denoise_config as cfg
from tests.builtin.test_display_controls_support import (
    ensure_app,
    process_events,
    write_synthetic_4d,
)


def _write_synthetic_3d(path: Path, shape=(10, 10, 12)) -> Path:
    rng = np.random.default_rng(7)
    data = rng.normal(loc=5.0, scale=1.0, size=shape).astype(np.float32)
    data[5, 5, 6] = 80.0
    np.savez(
        path,
        data=data,
        kx=np.linspace(-1.0, 1.0, shape[0]),
        ky=np.linspace(-1.0, 1.0, shape[1]),
        energy=np.linspace(-0.5, 0.1, shape[2]),
    )
    return path


class DenoisePopupAndButtonsUITests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def test_popup_filters_by_page_dim_and_separates_4d_with_dashed_divider(self):
        widget = DenoisePipelineWidget()
        try:
            # 1) 纯 3D 视图：仅 6 种 3D 算法，无 4D 虚线分隔
            widget.set_page_context("3d", has_4d=False, supported=True)
            self.assertEqual(len(widget.method_popup.primary_choices), 6)
            self.assertEqual(len(widget.method_popup.extra_4d_choices), 0)
            self.assertFalse(widget.method_popup.has_4d_divider())

            # 2) 4D 扫描数据的 3D 视图：上方 6 种 3D + 虚线分隔 + 下方 5 种 4D 跨帧
            widget.set_page_context("3d", has_4d=True, supported=True)
            self.assertEqual(len(widget.method_popup.primary_choices), 6)
            self.assertEqual(len(widget.method_popup.extra_4d_choices), 5)
            self.assertTrue(widget.method_popup.has_4d_divider())
            self.assertEqual(
                [c.name for c in widget.method_popup.extra_4d_choices],
                list(cfg.DENOISE_METHODS_4D),
            )

            # 3) 2D 视图：仅 6 种 2D 算法
            widget.set_page_context("2d", has_4d=False, supported=True)
            self.assertEqual(
                [c.name for c in widget.method_popup.choices],
                list(cfg.DENOISE_METHODS_2D),
            )
            self.assertFalse(widget.method_popup.has_4d_divider())

            # 4) 1D 曲线：仅 4 种 1D 算法（NLM 与低秩 SVD 隐去）
            widget.set_page_context("1d", has_4d=False, supported=True)
            self.assertEqual(
                [c.name for c in widget.method_popup.choices],
                list(cfg.DENOISE_METHODS_1D),
            )
            for name in [c.name for c in widget.method_popup.choices]:
                self.assertNotIn("非局部均值", name)
                self.assertNotIn("SVD", name)
        finally:
            widget.close()
            widget.deleteLater()

    def test_ancestor_buttons_are_icon_only_compact_no_focus_and_highlight_without_text(self):
        widget = DenoisePipelineWidget()
        try:
            widget.show()
            process_events(self.app, rounds=2)
            # 无父页时隐藏三个按钮
            widget.set_ancestor_controls(ancestor_count=0, inspect_level=0, has_updates=False)
            self.assertFalse(widget.ancestor_controls_host.isVisible())

            # 有 2 级祖先且父页有变化
            widget.set_ancestor_controls(ancestor_count=2, inspect_level=0, has_updates=True)
            self.assertTrue(widget.ancestor_controls_host.isVisible())
            for btn in (
                widget.ancestor_up_button,
                widget.ancestor_down_button,
                widget.ancestor_sync_button,
            ):
                self.assertEqual(btn.text(), "")
                self.assertEqual(btn.focusPolicy(), Qt.NoFocus)
                self.assertEqual(btn.width(), 20)
                self.assertEqual(btn.height(), 20)
            self.assertTrue(widget.ancestor_up_button.isEnabled())
            self.assertFalse(widget.ancestor_down_button.isEnabled())
            self.assertTrue(widget.ancestor_sync_button.isEnabled())
            self.assertTrue(widget.ancestor_sync_button.is_alert())
            # 本页状态下更新按钮变化时不添加额外文字提示
            self.assertEqual(widget.caption_label.text(), "按顺序处理 · 自动生效")

            # 向上查看父页（level=1）：只读锁定预览，add_button 隐藏
            widget.set_ancestor_controls(
                ancestor_count=2,
                inspect_level=1,
                has_updates=True,
                inspected_title="切片页",
                inspected_nodes=[{"label": cfg.GAUSSIAN_2D_METHOD_NAME, "params": {"sigma_x": 1.5, "sigma_y": 1.5}}],
            )
            self.assertTrue(widget.ancestor_up_button.isEnabled())
            self.assertTrue(widget.ancestor_down_button.isEnabled())
            self.assertFalse(widget.add_button.isVisible())
            self.assertEqual(len(widget._nodes), 1)

            # 向上到最顶层祖父页（level=2）：up 禁用
            widget.set_ancestor_controls(
                ancestor_count=2,
                inspect_level=2,
                has_updates=False,
                inspected_title="主页",
                inspected_nodes=[],
            )
            self.assertFalse(widget.ancestor_up_button.isEnabled())
            self.assertTrue(widget.ancestor_down_button.isEnabled())
            self.assertFalse(widget.ancestor_sync_button.isEnabled())
            self.assertFalse(widget.ancestor_sync_button.is_alert())
        finally:
            widget.close()
            widget.deleteLater()


class DenoisePerPageIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def setUp(self):
        # Windows 上刚导出的文件可能被扫描短暂占用；清理失败不改变测试结论。
        self._tmp = tempfile.TemporaryDirectory(
            prefix="bandscope-page-denoise-", ignore_cleanup_errors=True
        )
        self.tmp_root = Path(self._tmp.name)
        self.runtime = None

    def tearDown(self):
        if self.runtime is not None:
            try:
                self.runtime.shutdown()
            except Exception:
                pass
            self.runtime = None
        process_events(self.app, rounds=5)
        self._tmp.cleanup()

    def _wait_applied(self, pipeline, page_id: str, timeout_s: float = 5.0):
        import time

        deadline = time.monotonic() + float(timeout_s)
        while time.monotonic() < deadline:
            process_events(self.app, rounds=2)
            st = pipeline.status(page_id=page_id)
            if st in ("applied", "error"):
                return st
            time.sleep(0.01)
        return pipeline.status(page_id=page_id)

    def test_per_page_scope_preexisting_child_unchanged_and_three_level_cascade_sync(self):
        fixture = write_synthetic_4d(self.tmp_root / "sample_4d.npz", shape=(10, 10, 12, 5))
        data_root = self.tmp_root / "data_root"
        settings = data_root / "settings"
        settings.mkdir(parents=True, exist_ok=True)
        (settings / "builtin.data.json").write_text(
            json.dumps({"derived_root": str(self.tmp_root / "derived")}),
            encoding="utf-8",
        )
        runtime = KernelRuntime(data_root=data_root)
        receipt = runtime.boot()
        self.runtime = runtime
        self.assertTrue(receipt.ok, receipt.to_dict())
        ws = runtime.services.lookup(CORE_WORKSPACE)
        data = runtime.services.lookup(CORE_DATA)
        canvas = runtime.services.lookup(CORE_CANVAS)
        shell = runtime.services.lookup(CORE_SHELL)
        spectral_plugin = runtime.active_instance("builtin.spectral_analysis").plugin
        pipeline = runtime.services.lookup(PIPELINE_SERVICE_ID)
        self.assertIsNotNone(pipeline)

        # 加载 4D 数据源并创建 3D 根页 P0
        load_rec = data.load_source(fixture["path"], display_name="合成 4D")
        self.assertTrue(load_rec.ok, load_rec.message)
        process_events(self.app, rounds=4)
        root_pages = [p for p in ws.list_pages() if getattr(p, "parent_page_id", None) is None]
        if root_pages:
            p0_id = root_pages[0].page_id
        else:
            p0_rec = ws.create_page(
                "builtin:home",
                source_id=load_rec.source_id,
                title="主页",
                open_view=True,
                activate=True,
            )
            self.assertTrue(p0_rec.ok, p0_rec.message)
            p0_id = p0_rec.page_id
        ws.activate_page(p0_id)
        process_events(self.app, rounds=4)

        # 确认 P0 识别为 3D 且 has_4d=True
        ctx_p0 = pipeline.page_context(p0_id)
        self.assertEqual(ctx_p0["page_dim"], "3d")
        self.assertTrue(ctx_p0["has_4d"])

        # 1) 在 P0 应用去噪之前，先派生一个 2D 轴切片子页 S0
        s0_rec = ws.create_page(
            "builtin:axis_integral",
            source_id=load_rec.source_id,
            parent_page_id=p0_id,
            params={"axis_index": 2, "low": 4, "up": 6, "source_page_id": p0_id},
            title="S0_before_denoise",
            open_view=True,
            activate=True,
        )
        self.assertTrue(s0_rec.ok)
        s0_id = s0_rec.page_id
        process_events(self.app, rounds=4)
        s0_raw_before = np.asarray(
            data.capture_view_data(page_id=s0_id, scope="source_raw").array
        ).copy()

        # 2) 切回 P0 并应用 3D 高斯去噪 A（sigma=1.5）
        ws.activate_page(p0_id)
        process_events(self.app, rounds=3)
        pipeline.set_pipeline(
            [{"id": "g_a", "label": cfg.GAUSSIAN_METHOD_NAME, "params": {"sigma_kx": 1.5, "sigma_ky": 1.5, "sigma_e": 1.5}}],
            page_id=p0_id,
        )
        pipeline.apply_async(page_id=p0_id)
        self.assertEqual(self._wait_applied(pipeline, p0_id), "applied")

        # 校验：P0 的数据已去噪；但应用前已存在的 S0 抓取的源体保持未去噪！
        p0_after_a = np.asarray(data.capture_view_data(page_id=p0_id, scope="source_raw").array)
        s0_after_p0_a = np.asarray(data.capture_view_data(page_id=s0_id, scope="source_raw").array)
        self.assertFalse(np.allclose(p0_after_a, s0_raw_before))
        np.testing.assert_array_equal(s0_after_p0_a, s0_raw_before)
        # 且 S0 的祖先更新检测为 True（待更新）
        self.assertTrue(pipeline.ancestor_update_status(s0_id, from_level=1)["has_updates"])

        # 3) 应用去噪 A 之后，派生 2D 轴切片子页 S1 → S1 自动沿用去噪 A！
        s1_rec = ws.create_page(
            "builtin:axis_integral",
            source_id=load_rec.source_id,
            parent_page_id=p0_id,
            params={"axis_index": 2, "low": 4, "up": 6, "source_page_id": p0_id},
            title="S1_after_denoise",
            open_view=True,
            activate=True,
        )
        self.assertTrue(s1_rec.ok)
        s1_id = s1_rec.page_id
        process_events(self.app, rounds=4)
        s1_src = np.asarray(data.capture_view_data(page_id=s1_id, scope="source_raw").array)
        np.testing.assert_allclose(s1_src, p0_after_a, atol=1e-6)
        self.assertFalse(pipeline.ancestor_update_status(s1_id, from_level=1)["has_updates"])

        # 4) 在 S1（2D 页）上添加 2D 高斯去噪 D1，切回 P0 再切回 S1，关闭 S1 视图再重开仍记忆 D1
        ctx_s1 = pipeline.page_context(s1_id)
        self.assertEqual(ctx_s1["page_dim"], "2d")
        pipeline.set_pipeline(
            [{"id": "g2d_1", "label": cfg.GAUSSIAN_2D_METHOD_NAME, "params": {"sigma_x": 1.2, "sigma_y": 1.2}}],
            page_id=s1_id,
        )
        res_s1 = pipeline.apply_async(page_id=s1_id)
        self.assertTrue(res_s1["ok"])
        self.assertEqual(res_s1["status"], "applied")

        ws.activate_page(p0_id)
        process_events(self.app, rounds=3)
        self.assertEqual(pipeline.current_nodes()[0]["id"], "g_a")

        # 关闭 S1 视图槽再重新从页面树打开，验证 D1 完整保留
        s1_views = [v.view_id for v in ws.list_views() if v.page_id == s1_id]
        for vid in s1_views:
            ws.close_view(vid)
        process_events(self.app, rounds=3)
        ws.activate_page(s1_id)
        process_events(self.app, rounds=4)
        self.assertEqual(pipeline.current_nodes(s1_id)[0]["id"], "g2d_1")

        # 5) 三级派生：从含 E 轴的 2D 切片 S2 派生 1D Energy-DOS 子页 C1
        s2_rec = ws.create_page(
            "builtin:axis_integral",
            source_id=load_rec.source_id,
            parent_page_id=p0_id,
            params={"axis_index": 0, "low": 3, "up": 5, "source_page_id": p0_id},
            title="S2_YE_slice",
            open_view=True,
            activate=True,
        )
        self.assertTrue(s2_rec.ok, s2_rec.message)
        s1_id = s2_rec.page_id
        process_events(self.app, rounds=4)
        pipeline.set_pipeline(
            [{"id": "g2d_1", "label": cfg.GAUSSIAN_2D_METHOD_NAME, "params": {"sigma_x": 1.2, "sigma_y": 1.2}}],
            page_id=s1_id,
        )
        self.assertTrue(pipeline.apply_async(page_id=s1_id)["ok"])
        process_events(self.app, rounds=3)
        c1_receipt = spectral_plugin.runtime.create_energy_dos(s1_id, open_view=True, activate=True)
        self.assertTrue(c1_receipt.ok, c1_receipt.message)
        c1_id = c1_receipt.page_id
        process_events(self.app, rounds=4)

        self.assertEqual(pipeline.page_context(c1_id)["page_dim"], "1d")
        chain_c1 = pipeline.ancestor_chain(c1_id)
        # chain_c1: [level0=C1, level1=S1(locked D1), level2=P0(locked A)]
        self.assertEqual(len(chain_c1), 3)
        self.assertEqual(chain_c1[1]["page_id"], s1_id)
        self.assertEqual(chain_c1[1]["nodes"][0]["id"], "g2d_1")
        self.assertEqual(chain_c1[2]["page_id"], p0_id)
        self.assertEqual(chain_c1[2]["nodes"][0]["id"], "g_a")
        self.assertFalse(pipeline.ancestor_update_status(c1_id, from_level=1)["has_updates"])

        # 记录 C1 创建时的曲线
        c1_page_before = ws.get_page(c1_id)
        c1_y_before = np.asarray(c1_page_before.provenance["params"]["base_curve"]["y_data"], dtype=np.float64).copy()

        # 6) 同时修改祖父页 P0 为 4D 高斯 B、修改父页 S1 为 2D 高斯 D2（sigma=3.0）
        ws.activate_page(p0_id)
        process_events(self.app, rounds=2)
        pipeline.set_pipeline(
            [{"id": "g4d_b", "label": cfg.GAUSSIAN_4D_METHOD_NAME, "params": {"sigma_kx": 2.5, "sigma_ky": 2.5, "sigma_e": 2.5, "sigma_t": 1.0}}],
            page_id=p0_id,
        )
        pipeline.apply_async(page_id=p0_id)
        self.assertEqual(self._wait_applied(pipeline, p0_id), "applied")

        ws.activate_page(s1_id)
        process_events(self.app, rounds=2)
        pipeline.set_pipeline(
            [{"id": "g2d_2", "label": cfg.GAUSSIAN_2D_METHOD_NAME, "params": {"sigma_x": 3.0, "sigma_y": 3.0}}],
            page_id=s1_id,
        )
        self.assertTrue(pipeline.apply_async(page_id=s1_id)["ok"])

        # 注意：S1 自己未点更新，所以 S1 锁定的 P0 仍是 g_a！
        self.assertEqual(pipeline.ancestor_chain(s1_id)[1]["nodes"][0]["id"], "g_a")

        # 7) 切到 C1：未点更新前，C1 数据不变；在父页级（from_level=1）检测到两级均有更新
        ws.activate_page(c1_id)
        process_events(self.app, rounds=3)
        c1_y_still = np.asarray(ws.get_page(c1_id).provenance["params"]["base_curve"]["y_data"], dtype=np.float64)
        np.testing.assert_allclose(c1_y_still, c1_y_before)
        upd_status = pipeline.ancestor_update_status(c1_id, from_level=1)
        self.assertTrue(upd_status["has_updates"])
        self.assertEqual(upd_status["stale_levels"], [1, 2])

        # 在 C1 切到父页级（from_level=1）点击更新 → 级联更新父页 S1（g2d_2）及祖父页 P0（g4d_b）！
        sync_res = pipeline.sync_ancestors(c1_id, from_level=1)
        self.assertTrue(sync_res["ok"])
        self.assertEqual(sync_res["updated_levels"], [1, 2])
        process_events(self.app, rounds=5)

        chain_c1_after = pipeline.ancestor_chain(c1_id)
        self.assertEqual(chain_c1_after[1]["nodes"][0]["id"], "g2d_2")
        self.assertEqual(chain_c1_after[2]["nodes"][0]["id"], "g4d_b")
        self.assertFalse(pipeline.ancestor_update_status(c1_id, from_level=1)["has_updates"])

        # C1 曲线已按最新上级重算
        c1_y_after = np.asarray(ws.get_page(c1_id).provenance["params"]["base_curve"]["y_data"], dtype=np.float64)
        self.assertFalse(np.allclose(c1_y_after, c1_y_before))

        # 关键隔离校验：C1 点更新绝不反向改动父页 S1 自己锁定的 P0 快照（仍为 g_a）！
        self.assertEqual(pipeline.ancestor_chain(s1_id)[1]["nodes"][0]["id"], "g_a")

        # 7b) 验证 from_level=2（在祖父页层点击更新）：只更新祖父页及以上，保留 level=1 父页锁定不变
        ws.activate_page(p0_id)
        process_events(self.app, rounds=2)
        pipeline.set_pipeline(
            [{"id": "g_c", "label": cfg.GAUSSIAN_METHOD_NAME, "params": {"sigma_kx": 0.8, "sigma_ky": 0.8, "sigma_e": 0.8}}],
            page_id=p0_id,
        )
        pipeline.apply_async(page_id=p0_id)
        self.assertEqual(self._wait_applied(pipeline, p0_id), "applied")

        ws.activate_page(s1_id)
        process_events(self.app, rounds=2)
        pipeline.set_pipeline(
            [{"id": "g2d_3", "label": cfg.GAUSSIAN_2D_METHOD_NAME, "params": {"sigma_x": 0.5, "sigma_y": 0.5}}],
            page_id=s1_id,
        )
        self.assertTrue(pipeline.apply_async(page_id=s1_id)["ok"])

        ws.activate_page(c1_id)
        process_events(self.app, rounds=3)
        sync_l2 = pipeline.sync_ancestors(c1_id, from_level=2)
        self.assertTrue(sync_l2["ok"])
        self.assertEqual(sync_l2["updated_levels"], [2])
        chain_after_l2 = pipeline.ancestor_chain(c1_id)
        self.assertEqual(chain_after_l2[1]["nodes"][0]["id"], "g2d_2")  # level=1 保持锁定
        self.assertEqual(chain_after_l2[2]["nodes"][0]["id"], "g_c")    # level=2 已更新

        # 8) 配方保存/恢复（v2 多页去噪与锁定链完整往返）
        persistence = runtime.services.lookup(CORE_PERSISTENCE)
        if persistence is not None:
            saved_snap = pipeline.state_snapshot()
            self.assertEqual(saved_snap["schema_version"], 2)
            self.assertIn(p0_id, saved_snap["pages"])
            self.assertIn(s1_id, saved_snap["pages"])
            self.assertIn(c1_id, saved_snap["pages"])

    def test_denoise_persists_through_levels_adjustment_and_image_export_for_3d_2d_1d(self):
        """回归验证：调整色阶绝不移除去噪效果，且 3D/2D/1D 出版图与文件导出均输出去噪后数据。"""
        from bandscope.contracts.services import CORE_EXPORT

        fixture = write_synthetic_4d(self.tmp_root / "levels_export_4d.npz", shape=(10, 10, 12, 4))
        # 注入强烈脉冲噪点，便于区分去噪前后差异
        with np.load(fixture["path"]) as raw_npz_file:
            raw_npz = {key: np.asarray(raw_npz_file[key]) for key in raw_npz_file.files}
        data_key = next(k for k, v in raw_npz.items() if np.asarray(v).ndim == 4)
        noisy = np.array(raw_npz[data_key], dtype=np.float32, copy=True)
        noisy[5, 5, 6, :] = 500.0
        raw_npz[data_key] = noisy
        np.savez(fixture["path"], **raw_npz)

        data_root = self.tmp_root / "data_root_le"
        settings = data_root / "settings"
        settings.mkdir(parents=True, exist_ok=True)
        (settings / "builtin.data.json").write_text(
            json.dumps({"derived_root": str(self.tmp_root / "derived_le")}),
            encoding="utf-8",
        )
        runtime = KernelRuntime(data_root=data_root)
        receipt = runtime.boot()
        self.runtime = runtime
        self.assertTrue(receipt.ok, receipt.to_dict())

        ws = runtime.services.lookup(CORE_WORKSPACE)
        data = runtime.services.lookup(CORE_DATA)
        canvas = runtime.services.lookup(CORE_CANVAS)
        export_svc = runtime.services.lookup(CORE_EXPORT)
        display_state = runtime.services.lookup("builtin.display_controls.state")
        spectral_plugin = runtime.active_instance("builtin.spectral_analysis").plugin
        slicing_plugin = runtime.active_instance("builtin.slicing").plugin
        pipeline = runtime.services.lookup(PIPELINE_SERVICE_ID)

        load_rec = data.load_source(fixture["path"], display_name="脉冲4D")
        self.assertTrue(load_rec.ok, load_rec.message)
        process_events(self.app, rounds=4)

        p0_rec = ws.create_page("builtin:home", source_id=load_rec.source_id, title="主页", open_view=True, activate=True)
        self.assertTrue(p0_rec.ok)
        p0_id = p0_rec.page_id
        p0_view_id = p0_rec.view_id
        process_events(self.app, rounds=4)

        # ---- 1) 3D 视图：去噪 → 动色阶（display_only）→ 出版图快照 ----
        pub_3d_before = export_svc.capture_publication_snapshot(p0_id)
        vol_3d_before = np.asarray(pub_3d_before.payload["volume"], dtype=np.float32).copy()
        self.assertGreater(float(vol_3d_before[5, 5, 6]), 400.0)

        pipeline.set_pipeline(
            [{"id": "m3d", "label": cfg.MEDIAN_METHOD_NAME, "params": {"size_kx": 3, "size_ky": 3, "size_e": 3}}],
            page_id=p0_id,
        )
        pipeline.apply_async(page_id=p0_id)
        self.assertEqual(self._wait_applied(pipeline, p0_id), "applied")
        process_events(self.app, rounds=4)

        # 调整 3D 色阶（display_only=True 预览 + 提交）
        display_state.set_levels(
            p0_id, 0.05, 0.5, 0.95, quality="preview", cause="levels_drag", display_only=True
        )
        process_events(self.app, rounds=4)
        display_state.set_levels(
            p0_id, 0.05, 0.5, 0.95, quality="exact", cause="levels_commit", display_only=True
        )
        process_events(self.app, rounds=4)

        # 校验 3D 视图当前快照与出版图快照均已消除 500.0 脉冲
        snap_3d_view = canvas.capture_view_snapshot(p0_view_id)
        if snap_3d_view is not None:
            self.assertLess(float(np.asarray(snap_3d_view.array)[5, 5, 6]), 100.0)
        pub_3d_after = export_svc.capture_publication_snapshot(p0_id)
        vol_3d_after = np.asarray(pub_3d_after.payload["volume"], dtype=np.float32)
        self.assertLess(float(vol_3d_after[5, 5, 6]), 100.0)

        # ---- 2) 2D 轴切片（未继承 3D 去噪：先清空 P0 去噪再建 S1，确保脉冲在 2D 中可见）----
        pipeline.set_pipeline([], page_id=p0_id)
        pipeline.apply_async(page_id=p0_id)
        self.assertEqual(self._wait_applied(pipeline, p0_id), "applied")

        s1_rec = ws.create_page(
            "builtin:axis_integral",
            source_id=load_rec.source_id,
            parent_page_id=p0_id,
            params={"axis_index": 0, "low": 5, "up": 5, "source_page_id": p0_id},
            title="S1_YE",
            open_view=True,
            activate=True,
        )
        self.assertTrue(s1_rec.ok)
        s1_id = s1_rec.page_id
        s1_view_id = s1_rec.view_id
        process_events(self.app, rounds=4)

        pub_2d_before = export_svc.capture_publication_snapshot(s1_id)
        img_2d_before = np.asarray(pub_2d_before.payload["image"], dtype=np.float32).copy()
        self.assertGreater(float(np.nanmax(img_2d_before)), 400.0)

        # 应用 2D 中值滤波消除脉冲
        pipeline.set_pipeline(
            [{"id": "m2d", "label": cfg.MEDIAN_2D_METHOD_NAME, "params": {"size_x": 3, "size_y": 3}}],
            page_id=s1_id,
        )
        self.assertTrue(pipeline.apply_async(page_id=s1_id)["ok"])
        process_events(self.app, rounds=4)

        # 调整 2D 色阶（preview + exact，触发 integrate_metadata 生成 enhancement RGBA 与 display_only 刷新）
        display_state.set_levels(
            s1_id, 0.05, 0.5, 0.95, quality="preview", cause="levels_drag", display_only=True
        )
        process_events(self.app, rounds=4)
        display_state.set_levels(
            s1_id, 0.05, 0.5, 0.95, quality="exact", cause="levels_commit", display_only=True
        )
        process_events(self.app, rounds=4)

        # 验证实时画布、渲染模型 array、enhancement 通道与出版图导出全部为去噪后图像（最大峰值远小于 400）
        snap_2d_view = canvas.capture_view_snapshot(s1_view_id)
        if snap_2d_view is not None:
            self.assertLess(float(np.nanmax(np.asarray(snap_2d_view.array))), 100.0)
        s1_page = ws.get_page(s1_id)
        model_2d_after_levels = slicing_plugin.runtime.axis_provider.compute_render_model(s1_page, data, None)
        self.assertLess(float(np.nanmax(np.asarray(model_2d_after_levels.array))), 100.0)
        enh = (model_2d_after_levels.metadata or {}).get("enhancement")
        if isinstance(enh, dict) and enh.get("color") is not None:
            color_arr = np.asarray(enh["color"], dtype=np.float64)
            self.assertEqual(color_arr.shape, model_2d_after_levels.array.shape)
            bg_info = enh.get("background_level_info") or {}
            if "data_max" in bg_info:
                self.assertLess(float(bg_info["data_max"]), 100.0)
        pub_2d_after = export_svc.capture_publication_snapshot(s1_id)
        img_2d_after = np.asarray(pub_2d_after.payload["image"], dtype=np.float32)
        self.assertLess(float(np.nanmax(img_2d_after)), 100.0)
        self.assertLess(float(pub_2d_after.payload["level_info"]["data_max"]), 100.0)

        # 真实离屏渲染 2D 出版图 PNG，确保导出文件正常生成且基于去噪后的快照
        from bandscope.exporting.publication_export import render_and_save
        from bandscope.exporting.publication_models import OutputOptions, styles_for_family

        png_2d_path = self.tmp_root / "s1_denoised.png"
        render_and_save(
            pub_2d_after,
            styles_for_family("2d")[0],
            {},
            OutputOptions(fmt="png", dpi=100, width_mm=80.0),
            str(png_2d_path),
        )
        self.assertTrue(png_2d_path.is_file() and png_2d_path.stat().st_size > 1000)

        # 验证 2D 文件导出（npz）也是去噪后的数据
        npz_path = self.tmp_root / "s1_denoised.npz"
        exp_npz = export_svc.export_page(s1_id, "npz", str(npz_path), overwrite=True)
        self.assertTrue(exp_npz.ok, exp_npz.message)
        with np.load(npz_path) as exported_npz:
            self.assertLess(float(np.nanmax(exported_npz["sample"])), 100.0)

        # ---- 3) 1D 曲线页：去噪 → 出版图快照与 CSV 导出 ----
        # 从未去噪的 2D 切片（先清空 S1 去噪）派生 Energy-DOS，使 1D 曲线带有 500.0 尖峰
        pipeline.set_pipeline([], page_id=s1_id)
        self.assertTrue(pipeline.apply_async(page_id=s1_id)["ok"])
        process_events(self.app, rounds=3)
        c1_rec = spectral_plugin.runtime.create_energy_dos(s1_id, open_view=True, activate=True)
        self.assertTrue(c1_rec.ok, c1_rec.message)
        c1_id = c1_rec.page_id
        process_events(self.app, rounds=4)

        pub_1d_before = export_svc.capture_publication_snapshot(c1_id)
        y_1d_before = np.asarray(pub_1d_before.payload["curve"]["y"], dtype=np.float64).copy()
        spike_idx = int(np.argmax(y_1d_before))
        neighbor_idx = spike_idx - 1 if spike_idx > 0 else spike_idx + 1
        self.assertGreater(float(y_1d_before[spike_idx] - y_1d_before[neighbor_idx]), 300.0)

        # 应用 1D 中值滤波消除尖峰
        pipeline.set_pipeline(
            [{"id": "m1d", "label": cfg.MEDIAN_1D_METHOD_NAME, "params": {"size": 3}}],
            page_id=c1_id,
        )
        self.assertTrue(pipeline.apply_async(page_id=c1_id)["ok"])
        process_events(self.app, rounds=4)

        pub_1d_after = export_svc.capture_publication_snapshot(c1_id)
        y_1d_after = np.asarray(pub_1d_after.payload["curve"]["y"], dtype=np.float64)
        self.assertLess(float(y_1d_after[spike_idx]), float(y_1d_before[spike_idx]) - 300.0)

        # 同时验证 1D CSV 导出数值与去噪后出版图完全一致（尖峰已消除，按 x 对齐比较）
        csv_path = self.tmp_root / "c1_denoised.csv"
        exp_csv = export_svc.export_page(c1_id, "csv", str(csv_path), overwrite=True)
        self.assertTrue(exp_csv.ok, exp_csv.message)
        csv_text = csv_path.read_text(encoding="utf-8")
        csv_x = []
        csv_y = []
        for line in csv_text.splitlines()[1:]:
            parts = [p.strip() for p in line.split(",") if p.strip()]
            if len(parts) >= 2:
                try:
                    csv_x.append(float(parts[0]))
                    csv_y.append(float(parts[1]))
                except ValueError:
                    pass
        x_1d_after = np.asarray(pub_1d_after.payload["curve"]["x"], dtype=np.float64)
        self.assertEqual(len(csv_y), len(y_1d_after))
        order_csv = np.argsort(csv_x)
        order_pub = np.argsort(x_1d_after)
        np.testing.assert_allclose(np.asarray(csv_x)[order_csv], x_1d_after[order_pub], rtol=1e-4, atol=1e-4)
        np.testing.assert_allclose(np.asarray(csv_y)[order_csv], y_1d_after[order_pub], rtol=1e-4, atol=1e-4)


if __name__ == "__main__":
    unittest.main()
