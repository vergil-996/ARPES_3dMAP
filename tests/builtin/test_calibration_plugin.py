# -*- coding: utf-8 -*-
"""builtin.calibration 2.0 插件验收：快照对话框、派生数据源、导出回读与 Agent 工具。"""
from __future__ import annotations

import dataclasses
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("MPLBACKEND", "Agg")

import numpy as np

from PyQt5.QtCore import QCoreApplication, QEvent
from PyQt5.QtWidgets import QApplication

from bandscope.builtin.calibration.snapshot import (
    SnapshotCalibrationData,
    build_calibrated_payload,
    energy_result,
    momentum_result,
)
from bandscope.contracts.data import DataKind, Volume3D, Volume4D
from bandscope.contracts.errors import ErrorCode
from bandscope.contracts.services import (
    CORE_CANVAS,
    CORE_DATA,
    CORE_SHELL,
    CORE_WORKSPACE,
    EXT_AGENT_TOOLS,
    EXT_PAGE_TYPES,
    EXT_UI_SLOTS,
)
from bandscope.core.analyzer_core import AnalyzerCore
from bandscope.core.axis_mapping import AXIS_MAPPING_VERSION
from bandscope.kernel.lifecycle import KernelRuntime
from bandscope.processing.energy_calibration import (
    calibrate_energy_axis,
    set_energy_zero,
)
from bandscope.processing.momentum_calibration import (
    calibrate_momentum_axes,
    set_momentum_zero,
)

from tests.integration._v2_slice_support import write_synthetic_4d


def ensure_app() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication(sys.argv[:1])
    return app


def process_events(app: QApplication, rounds: int = 3) -> None:
    for _ in range(rounds):
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        app.processEvents()


def write_static_3d(path: Path) -> dict:
    shape = (4, 3, 5)
    data = (np.arange(np.prod(shape), dtype=np.float32).reshape(shape) / 7.0).astype(np.float32)
    kx = np.array([-1.6, -0.4, 0.4, 1.6], dtype=np.float64)
    ky = np.array([-2.0, 0.0, 2.0], dtype=np.float64)
    energy = np.array([1.6, 0.8, 0.0, -0.8, -1.6], dtype=np.float64)
    np.savez(
        str(path),
        sample=data,
        kx=kx,
        ky=ky,
        E=energy,
        axis_order=np.asarray(["X", "Y", "E"]),
        kx_unit=np.asarray(["Å⁻¹"]),
        ky_unit=np.asarray(["Å⁻¹"]),
        E_unit=np.asarray(["eV"]),
    )
    return {"path": path, "data": data, "kx": kx, "ky": ky, "E": energy}


class CalibrationPluginTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="bandscope-calibration-")
        self.tmp_root = Path(self._tmp.name)
        self.runtime = None

    def tearDown(self):
        if self.runtime is not None:
            try:
                self.runtime.shutdown()
            except Exception:
                pass
            self.runtime = None
        process_events(self.app, rounds=3)
        self._tmp.cleanup()

    def boot(self):
        data_root = self.tmp_root / "data"
        settings = data_root / "settings"
        settings.mkdir(parents=True, exist_ok=True)
        derived = self.tmp_root / "derived"
        (settings / "builtin.data.json").write_text(
            json.dumps({"derived_root": str(derived)}), encoding="utf-8"
        )
        runtime = KernelRuntime(data_root=data_root)
        receipt = runtime.boot()
        self.runtime = runtime
        self.assertTrue(receipt.ok, receipt.to_dict())
        self.assertIn("builtin.calibration", receipt.activated)
        instance = runtime.active_instance("builtin.calibration")
        self.assertIsNotNone(instance)
        self.plugin = instance.plugin
        self.ctx = instance.context
        workspace = runtime.services.lookup(CORE_WORKSPACE)
        data = runtime.services.lookup(CORE_DATA)
        canvas = runtime.services.lookup(CORE_CANVAS)
        shell = runtime.services.lookup(CORE_SHELL)
        return workspace, data, canvas, shell

    def load_source(self, data, *, name="syn4d.npz", shape=(4, 3, 5, 4)):
        fixture = write_synthetic_4d(self.tmp_root / name, shape=shape)
        receipt = data.load_source(str(fixture["path"]), display_name="合成 4D")
        self.assertTrue(receipt.ok, receipt.message)
        return fixture, receipt.source_id

    def make_home(self, workspace, source_id, params=None):
        receipt = workspace.create_page(
            "builtin:home",
            source_id=source_id,
            params=dict(params or {"frame_index": 0}),
            title="主页",
            open_view=False,
        )
        self.assertTrue(receipt.ok, receipt.message)
        return workspace.get_page(receipt.page_id)

    def source_snapshot(self, workspace, data, source_id):
        home = self.make_home(workspace, source_id)
        return data.capture_view_data(page_id=home.page_id, scope="source_raw")

    @staticmethod
    def axes_by_role(data, source_id):
        return {str(axis.role): axis for axis in data.list_axes(source_id)}

    # ------------------------------------------------------------------ 注册面
    def test_registration_slots_and_agent_tools(self):
        _workspace, _data, _canvas, _shell = self.boot()
        # 定标插件不声明任何新的页型贡献（页型由能谱分析等插件提供）
        self.assertIsNotNone(self.plugin.runtime)
        slots = {
            getattr(item, "item_id", ""): item
            for item in self.ctx.contributions(EXT_UI_SLOTS)
            if str(getattr(item, "item_id", "")).startswith("builtin.calibration:")
        }
        # 新架构：切片定标入口位于画布悬浮工具栏，在 XY/XZ/YZ 轴切片、路径切片结果页，
        # 以及横轴可为 E 的 1D 曲线页（内置单曲线 1D 与自定义多曲线页）显示。
        self.assertEqual(set(slots), {"builtin.calibration:slice_calibration", "builtin.calibration:solver"})
        self.assertEqual(slots["builtin.calibration:solver"].slot_id, "canvas.context_menu")
        slot_item = slots["builtin.calibration:slice_calibration"]
        self.assertEqual(slot_item.slot_id, "canvas.floating_toolbar")
        self.assertEqual(slot_item.when.view_kinds, ("2d", "1d", "custom"))
        self.assertEqual(
            set(slot_item.when.page_kinds),
            {
                "builtin:axis_integral",
                "builtin:axis_integral_crop",
                "builtin:path_slice",
                "builtin:edc_curve",
                "builtin:energy_dos",
                "builtin:generic_curve",
                "builtin:curve_comparison_1d",
                "builtin:log_curve",
                "builtin:generic_curves",
            },
        )
        self.assertIsNotNone(slot_item.enabled_when)
        tools = {
            getattr(item, "tool_id", ""): item
            for item in self.ctx.contributions(EXT_AGENT_TOOLS)
            if str(getattr(item, "tool_id", "")).startswith("builtin.calibration:")
        }
        self.assertEqual(
            set(tools),
            {
                "builtin.calibration:momentum_calibration",
                "builtin.calibration:momentum_zero",
                "builtin.calibration:energy_calibration",
                "builtin.calibration:energy_zero",
                "builtin.calibration:export_calibrated",
                "builtin.calibration:list_calibration_solvers",
                "builtin.calibration:preview_calibration",
                "builtin.calibration:request_calibration_commit",
                "builtin.calibration:cancel_calibration",
            },
        )
        commands = {"builtin.calibration:" + name for name in (
            "list_calibration_solvers", "preview_calibration", "request_calibration_commit", "cancel_calibration",
        )}
        for tool in tools.values():
            if tool.tool_id in commands:
                self.assertEqual(tool.command_id, tool.tool_id)
            else:
                self.assertTrue(callable(tool.handler))

    # ------------------------------------------------------------------ 快照适配
    def test_snapshot_adapter_matches_legacy_analyzer_core_coordinates(self):
        workspace, data, _canvas, _shell = self.boot()
        fixture, source_id = self.load_source(data)
        snapshot = self.source_snapshot(workspace, data, source_id)
        self.assertEqual(snapshot.kind, DataKind.VOLUME_4D)
        adapter = SnapshotCalibrationData(snapshot)
        self.assertTrue(adapter.has_scan)
        self.assertEqual(adapter.raw_data.shape, fixture["data"].shape)
        np.testing.assert_array_equal(adapter.raw_data, fixture["data"])
        np.testing.assert_allclose(adapter.coords["X"], fixture["kx"])
        np.testing.assert_allclose(adapter.coords["Y"], fixture["ky"])
        np.testing.assert_allclose(adapter.coords["E"], fixture["E"])
        np.testing.assert_allclose(adapter.coords["delay"], fixture["scan"])
        self.assertEqual(adapter.coord_units["X"], "Å⁻¹")
        self.assertEqual(adapter.coord_units["Y"], "Å⁻¹")
        self.assertEqual(adapter.coord_units["E"], "eV")
        # 与旧 AnalyzerCore 的坐标换算口径一致（含降序能量轴与夹持/外推）
        core = AnalyzerCore()
        success, info = core.load_npz(str(fixture["path"]))
        self.assertTrue(success, info)
        core.source_identity.future.result(timeout=5)
        for axis_key, coord_key in (("X", "X"), ("Y", "Y"), ("E", "E")):
            np.testing.assert_allclose(adapter.coords[coord_key], core.coords[coord_key])
            for value in (-2.5, -0.9, 0.0, 0.7, 2.8):
                np.testing.assert_allclose(
                    adapter.logical_to_physical(axis_key, value, clamp=True),
                    core.logical_to_physical(axis_key, value, clamp=True),
                )
                np.testing.assert_allclose(
                    adapter.logical_to_physical(axis_key, value, clamp=False),
                    core.logical_to_physical(axis_key, value, clamp=False),
                )
                physical = float(core.coords[coord_key][1] if core.coords[coord_key].size > 1 else 0.0)
                np.testing.assert_allclose(
                    adapter.physical_to_logical(axis_key, physical, clamp=True),
                    core.physical_to_logical(axis_key, physical, clamp=True),
                )
        # 3D 静态快照（无扫描轴）同样可适配
        static = write_static_3d(self.tmp_root / "static3d.npz")
        load = data.load_source(str(static["path"]), display_name="静态 3D")
        self.assertTrue(load.ok, load.message)
        static_snapshot = self.source_snapshot(workspace, data, load.source_id)
        self.assertEqual(static_snapshot.kind, DataKind.VOLUME_3D)
        static_adapter = SnapshotCalibrationData(static_snapshot)
        self.assertFalse(static_adapter.has_scan)
        self.assertEqual(static_adapter.raw_data.shape, (4, 3, 5, 1))
        result, _meta = momentum_result(
            static_snapshot, (0.0, 0.0), (1.0, 2.0), 1.0, unit="Å⁻¹"
        )
        self.assertIsInstance(result.volume, Volume3D)
        np.testing.assert_array_equal(result.volume.array, static["data"])
        self.assertEqual(result.volume.axes[0].unit, "Å⁻¹")

    # ------------------------------------------------------------------ 动量定标（默认原位）
    def test_momentum_and_zero_calibration_apply_in_place(self):
        workspace, data, _canvas, _shell = self.boot()
        fixture, source_id = self.load_source(data)
        snapshot = self.source_snapshot(workspace, data, source_id)
        page_ids_before = [page.page_id for page in workspace.list_pages(source_id)]
        auto_before = data.auto_assignment(source_id)
        point_a = (0.0, 0.0)
        point_b = (1.0, 2.0)
        target = 3.5
        zero_point = (1.0, 1.0)
        outcome = self.plugin.runtime.apply_momentum(
            point_a,
            point_b,
            target,
            "Å⁻¹",
            zero_point=zero_point,
            snapshot=snapshot,
        )
        self.assertTrue(outcome.get("ok"), outcome)
        self.assertEqual(outcome.get("mode"), "in_place")
        self.assertEqual(outcome["source_id"], source_id)
        self.assertEqual(outcome["source_id"], outcome.get("calibrated_source_id"))
        self.assertEqual(outcome["calibration"]["kind"], "momentum")
        # 默认路径：源与页面树保持不变
        self.assertEqual(len(list(data.list_sources())), 1)
        self.assertEqual(len(list(workspace.list_sources())), 1)
        self.assertEqual(
            [page.page_id for page in workspace.list_pages(source_id)], page_ids_before
        )
        expected = calibrate_momentum_axes(
            fixture["kx"],
            fixture["ky"],
            point_a,
            point_b,
            target,
            unit="Å⁻¹",
            zero_point=zero_point,
        )
        axes = self.axes_by_role(data, source_id)
        np.testing.assert_allclose(axes["X"].values, expected.x)
        np.testing.assert_allclose(axes["Y"].values, expected.y)
        self.assertEqual(axes["X"].unit, "Å⁻¹")
        self.assertEqual(axes["Y"].unit, "Å⁻¹")
        np.testing.assert_allclose(axes["E"].values, fixture["E"])
        self.assertEqual(axes["E"].unit, "eV")
        # 原始强度不变
        raw_snapshot = data.capture_view_data(scope="source_raw", include_source_transforms=False)
        np.testing.assert_array_equal(raw_snapshot.array, fixture["data"])
        derived_snapshot = self.plugin.runtime.last_snapshot
        self.assertIsNotNone(derived_snapshot)
        self.assertEqual(derived_snapshot.source_id, source_id)
        np.testing.assert_array_equal(derived_snapshot.array, fixture["data"])
        self.assertEqual(derived_snapshot.scan is not None, True)
        self.assertEqual(derived_snapshot.scan.frame_count, fixture["data"].shape[3])
        # 原始文件候选保留（供「恢复自动分配」清回定标前坐标）
        originals = data.original_coordinate_candidates(source_id)
        np.testing.assert_allclose(originals["kx"], fixture["kx"])
        np.testing.assert_allclose(originals["ky"], fixture["ky"])
        np.testing.assert_allclose(data.coordinate_candidates(source_id)["kx"], expected.x)
        # 仅应用零点：基于当前定标快照继续平移，保留比例与单位，仍原位
        zero_outcome = self.plugin.runtime.apply_momentum_zero(
            (1.0, 1.0), snapshot=derived_snapshot
        )
        self.assertTrue(zero_outcome.get("ok"), zero_outcome)
        self.assertEqual(zero_outcome["source_id"], source_id)
        self.assertEqual(len(list(data.list_sources())), 1)
        axes = self.axes_by_role(data, source_id)
        expected_zero = set_momentum_zero(expected.x, expected.y, (1.0, 1.0))
        np.testing.assert_allclose(axes["X"].values, expected_zero[0])
        np.testing.assert_allclose(axes["Y"].values, expected_zero[1])
        self.assertEqual(axes["X"].unit, "Å⁻¹")
        self.assertEqual(axes["Y"].unit, "Å⁻¹")
        self.assertEqual(data.auto_assignment(source_id).axis_roles, auto_before.axis_roles)
        # 「恢复自动分配」清回定标前坐标
        restore = data.reset_axes(source_id)
        self.assertTrue(restore.ok, restore.message)
        restored_axes = self.axes_by_role(data, source_id)
        np.testing.assert_allclose(restored_axes["X"].values, fixture["kx"])
        np.testing.assert_allclose(restored_axes["Y"].values, fixture["ky"])
        self.assertEqual(restored_axes["X"].unit, "Å⁻¹")
        self.assertEqual(len(list(data.list_sources())), 1)
        # 非法参数
        bad = self.plugin.runtime.apply_momentum(point_a, point_a, 1.0, snapshot=snapshot)
        self.assertFalse(bad.get("ok"))
        self.assertEqual(bad.get("code"), ErrorCode.INVALID_PARAMS.value)

    def test_momentum_calibration_as_new_source_explicit(self):
        workspace, data, _canvas, _shell = self.boot()
        fixture, source_id = self.load_source(data)
        snapshot = self.source_snapshot(workspace, data, source_id)
        old_page_ids = [page.page_id for page in workspace.list_pages(source_id)]
        point_a = (0.0, 0.0)
        point_b = (1.0, 2.0)
        target = 3.5
        outcome = self.plugin.runtime.apply_momentum(
            point_a,
            point_b,
            target,
            "Å⁻¹",
            snapshot=snapshot,
            as_new_source=True,
        )
        self.assertTrue(outcome.get("ok"), outcome)
        self.assertEqual(outcome.get("mode"), "derived")
        new_source_id = outcome["source_id"]
        self.assertNotEqual(new_source_id, source_id)
        self.assertEqual(outcome.get("calibrated_source_id"), new_source_id)
        # 显式派生：新源登记工作区、激活并建立主页，旧源与旧页面保留
        self.assertEqual(len(list(data.list_sources())), 2)
        source_records = {str(record.source_id): record for record in workspace.list_sources()}
        self.assertIn(new_source_id, source_records)
        self.assertEqual(str(workspace.active_source_id()), new_source_id)
        self.assertEqual(
            [page.page_id for page in workspace.list_pages(source_id)], old_page_ids
        )
        new_pages = list(workspace.list_pages(new_source_id))
        self.assertEqual(
            len([page for page in new_pages if page.page_kind == "builtin:home"]), 1
        )
        active_page = workspace.active_page()
        self.assertIsNotNone(active_page)
        self.assertEqual(str(active_page.source_id), new_source_id)
        record = active_page.provenance["params"].get("calibration_applied")
        self.assertIsInstance(record, dict)
        self.assertEqual(record.get("kind"), "momentum")
        self.assertEqual(record.get("origin_source_id"), source_id)
        self.assertEqual(record.get("calibrated_source_id"), new_source_id)
        expected = calibrate_momentum_axes(
            fixture["kx"],
            fixture["ky"],
            point_a,
            point_b,
            target,
            unit="Å⁻¹",
        )
        new_axes = self.axes_by_role(data, new_source_id)
        np.testing.assert_allclose(new_axes["X"].values, expected.x)
        np.testing.assert_allclose(new_axes["Y"].values, expected.y)
        np.testing.assert_allclose(new_axes["E"].values, fixture["E"])
        original_axes = self.axes_by_role(data, source_id)
        np.testing.assert_allclose(original_axes["X"].values, fixture["kx"])
        np.testing.assert_allclose(original_axes["Y"].values, fixture["ky"])
        np.testing.assert_array_equal(self.plugin.runtime.last_snapshot.array, fixture["data"])
        self.assertEqual(self.plugin.runtime.last_snapshot.source_id, new_source_id)
        # 派生源是独立文件：不承诺「恢复自动分配」回定标前坐标
        derived_original = data.original_coordinate_candidates(new_source_id)
        np.testing.assert_allclose(derived_original["kx"], expected.x)

    # ------------------------------------------------------------------ 能量定标（默认原位）
    def test_energy_and_zero_calibration_apply_in_place(self):
        workspace, data, _canvas, _shell = self.boot()
        fixture, source_id = self.load_source(data)
        snapshot = self.source_snapshot(workspace, data, source_id)
        page_ids_before = [page.page_id for page in workspace.list_pages(source_id)]
        reference, second, spacing, zero = 1.0, 3.0, 0.4, 2.0
        outcome = self.plugin.runtime.apply_energy(
            reference,
            second,
            spacing,
            "eV",
            zero_index=zero,
            snapshot=snapshot,
        )
        self.assertTrue(outcome.get("ok"), outcome)
        self.assertEqual(outcome.get("mode"), "in_place")
        self.assertEqual(outcome["source_id"], source_id)
        self.assertEqual(len(list(data.list_sources())), 1)
        self.assertEqual(
            [page.page_id for page in workspace.list_pages(source_id)], page_ids_before
        )
        expected = calibrate_energy_axis(
            fixture["E"],
            reference,
            second,
            spacing,
            unit="eV",
            zero_index=zero,
        )
        axes = self.axes_by_role(data, source_id)
        np.testing.assert_allclose(axes["E"].values, expected.energy)
        self.assertEqual(axes["E"].unit, "eV")
        np.testing.assert_allclose(axes["X"].values, fixture["kx"])
        np.testing.assert_allclose(axes["Y"].values, fixture["ky"])
        np.testing.assert_array_equal(
            self.plugin.runtime.last_snapshot.array, fixture["data"]
        )
        self.assertEqual(len(list(workspace.list_sources())), 1)
        # 仅应用零点：仍原位
        zero_outcome = self.plugin.runtime.apply_energy_zero(
            1.0, snapshot=self.plugin.runtime.last_snapshot
        )
        self.assertTrue(zero_outcome.get("ok"), zero_outcome)
        self.assertEqual(zero_outcome["source_id"], source_id)
        self.assertEqual(len(list(data.list_sources())), 1)
        axes = self.axes_by_role(data, source_id)
        np.testing.assert_allclose(
            axes["E"].values, set_energy_zero(expected.energy, 1.0)
        )
        self.assertEqual(axes["E"].unit, "eV")
        # 非法参数
        for args in ((1.0, 1.0, 0.5), (0.0, 2.0, -1.0)):
            bad = self.plugin.runtime.apply_energy(*args, snapshot=snapshot)
            self.assertFalse(bad.get("ok"))
            self.assertEqual(bad.get("code"), ErrorCode.INVALID_PARAMS.value)

    def test_energy_calibration_as_new_source_explicit(self):
        workspace, data, _canvas, _shell = self.boot()
        fixture, source_id = self.load_source(data)
        snapshot = self.source_snapshot(workspace, data, source_id)
        reference, second, spacing, zero = 1.0, 3.0, 0.4, 2.0
        outcome = self.plugin.runtime.apply_energy(
            reference,
            second,
            spacing,
            "eV",
            zero_index=zero,
            snapshot=snapshot,
            as_new_source=True,
        )
        self.assertTrue(outcome.get("ok"), outcome)
        self.assertEqual(outcome.get("mode"), "derived")
        new_source_id = outcome["source_id"]
        self.assertNotEqual(new_source_id, source_id)
        self.assertEqual(len(list(data.list_sources())), 2)
        self.assertEqual(str(workspace.active_source_id()), new_source_id)
        new_pages = list(workspace.list_pages(new_source_id))
        self.assertEqual(
            len([page for page in new_pages if page.page_kind == "builtin:home"]), 1
        )
        expected = calibrate_energy_axis(
            fixture["E"], reference, second, spacing, unit="eV", zero_index=zero
        )
        new_axes = self.axes_by_role(data, new_source_id)
        np.testing.assert_allclose(new_axes["E"].values, expected.energy)
        np.testing.assert_allclose(new_axes["X"].values, fixture["kx"])
        np.testing.assert_allclose(new_axes["Y"].values, fixture["ky"])
        original_axes = self.axes_by_role(data, source_id)
        np.testing.assert_allclose(original_axes["E"].values, fixture["E"])
        np.testing.assert_array_equal(
            self.plugin.runtime.last_snapshot.array, fixture["data"]
        )
        active_page = workspace.active_page()
        self.assertEqual(str(active_page.source_id), new_source_id)
        record = active_page.provenance["params"].get("calibration_applied")
        self.assertEqual(record.get("origin_source_id"), source_id)
        self.assertEqual(record.get("calibrated_source_id"), new_source_id)

    # ------------------------------------------------------------------ 载荷与导出
    def test_calibrated_payload_fields_and_npz_mat_roundtrip(self):
        workspace, data, _canvas, _shell = self.boot()
        fixture, source_id = self.load_source(data)
        snapshot = self.source_snapshot(workspace, data, source_id)
        payload = build_calibrated_payload(snapshot)
        np.testing.assert_array_equal(payload["sample"], fixture["data"])
        self.assertEqual(payload["axis_order"].tolist(), ["X", "Y", "E", "T"])
        self.assertEqual(
            payload["axis_mapping_version"].tolist(), [AXIS_MAPPING_VERSION]
        )
        self.assertEqual(
            payload["axis_coordinate_keys"].tolist(), ["kx", "ky", "E", "time"]
        )
        np.testing.assert_allclose(payload["kx"], fixture["kx"])
        np.testing.assert_allclose(payload["ky"], fixture["ky"])
        np.testing.assert_allclose(payload["E"], fixture["E"])
        np.testing.assert_allclose(payload["time"], fixture["scan"])
        self.assertEqual(payload["kx_unit"].tolist(), ["Å⁻¹"])
        self.assertEqual(payload["ky_unit"].tolist(), ["Å⁻¹"])
        self.assertEqual(payload["E_unit"].tolist(), ["eV"])
        self.assertIn("scan_type", payload)
        self.assertIn("scan_name", payload)
        self.assertIn("scan_unit", payload)
        # NPZ 导出并回读（2.0 数据服务加载器）
        npz_path = self.tmp_root / "calibrated.npz"
        outcome = self.plugin.runtime.export_calibrated(str(npz_path), snapshot=snapshot)
        self.assertTrue(outcome.get("ok"), outcome)
        loaded = data.load_source(str(npz_path), display_name="NPZ 回读")
        self.assertTrue(loaded.ok, loaded.message)
        axes = self.axes_by_role(data, loaded.source_id)
        np.testing.assert_allclose(axes["X"].values, fixture["kx"])
        np.testing.assert_allclose(axes["Y"].values, fixture["ky"])
        np.testing.assert_allclose(axes["E"].values, fixture["E"])
        self.assertEqual(axes["X"].unit, "Å⁻¹")
        self.assertEqual(axes["E"].unit, "eV")
        read_home = self.make_home(workspace, loaded.source_id)
        read_snapshot = data.capture_view_data(
            page_id=read_home.page_id, scope="source_raw"
        )
        np.testing.assert_allclose(read_snapshot.array, fixture["data"])
        # MAT 导出并回读
        mat_path = self.tmp_root / "calibrated.mat"
        outcome_mat = self.plugin.runtime.export_calibrated(
            str(mat_path), snapshot=snapshot
        )
        self.assertTrue(outcome_mat.get("ok"), outcome_mat)
        loaded_mat = data.load_source(str(mat_path), display_name="MAT 回读")
        self.assertTrue(loaded_mat.ok, loaded_mat.message)
        axes_mat = self.axes_by_role(data, loaded_mat.source_id)
        np.testing.assert_allclose(axes_mat["X"].values, fixture["kx"])
        np.testing.assert_allclose(axes_mat["Y"].values, fixture["ky"])
        np.testing.assert_allclose(axes_mat["E"].values, fixture["E"])
        self.assertEqual(axes_mat["E"].unit, "eV")
        # 扩展名拒绝
        bad = self.plugin.runtime.export_calibrated(
            str(self.tmp_root / "calibrated.txt"), snapshot=snapshot
        )
        self.assertFalse(bad.get("ok"))
        self.assertEqual(bad.get("code"), ErrorCode.OUTPUT_VALIDATION_FAILED.value)

    # ------------------------------------------------------------------ 对话框（动量）
    def test_momentum_dialog_snapshot_flow_point_click_apply_and_zero(self):
        workspace, data, _canvas, _shell = self.boot()
        fixture, source_id = self.load_source(data)
        snapshot = self.source_snapshot(workspace, data, source_id)
        dialog = self.plugin.runtime.open_momentum_dialog(snapshot=snapshot)
        self.app.processEvents()
        dialog.canvas.draw()
        self.app.processEvents()
        self.assertEqual(dialog.energy_slider.maximum(), 4)
        self.assertEqual(dialog.scan_slider.maximum(), 3)
        self.assertEqual(dialog.unit_edit.text(), "Å⁻¹")
        self.assertEqual(dialog.image.get_array().shape, (3, 4))
        # 用模拟 matplotlib 事件在画布上选 P1/P2
        dialog._on_canvas_press(
            SimpleNamespace(
                button=1, inaxes=dialog.axes,
                xdata=float(fixture["kx"][0]), ydata=float(fixture["ky"][0]),
            )
        )
        dialog._on_canvas_press(
            SimpleNamespace(
                button=1, inaxes=dialog.axes,
                xdata=float(fixture["kx"][3]), ydata=float(fixture["ky"][2]),
            )
        )
        np.testing.assert_allclose(dialog.point_a, (0.0, 0.0), atol=1e-2)
        np.testing.assert_allclose(dialog.point_b, (3.0, 2.0), atol=1e-2)
        dialog.distance_input.setValue(2.0)
        dialog.apply_button.click()
        self.app.processEvents()
        self.assertTrue(dialog._applied)
        self.assertTrue(dialog.save_button.isEnabled())
        # 第 4 阶段裁定：定标默认原位应用——数据源数量不变，坐标在原源上更新；
        # 显式派生新源（as_new_source=True）由 test_calibration_phase4 的用例覆盖。
        sources = list(workspace.list_sources())
        self.assertEqual(len(sources), 1)
        new_source = sources[0]
        self.assertEqual(new_source.source_id, source_id)
        expected = calibrate_momentum_axes(
            fixture["kx"],
            fixture["ky"],
            dialog.point_a,
            dialog.point_b,
            2.0,
            unit="Å⁻¹",
        )
        new_axes = self.axes_by_role(data, new_source.source_id)
        np.testing.assert_allclose(new_axes["X"].values, expected.x)
        np.testing.assert_allclose(new_axes["Y"].values, expected.y)
        self.assertEqual(dialog.snapshot.source_id, new_source.source_id)
        np.testing.assert_allclose(dialog.core.coords["X"], expected.x)
        # 仅应用零点（在当前已定标切片上选 K0）
        dialog.zero_button.click()
        self.assertTrue(dialog.zero_button.isChecked())
        zx = float(dialog.core.coords["X"][1])
        zy = float(dialog.core.coords["Y"][1])
        dialog._on_canvas_press(
            SimpleNamespace(button=1, inaxes=dialog.axes, xdata=zx, ydata=zy)
        )
        self.assertFalse(dialog.zero_button.isChecked())
        np.testing.assert_allclose(dialog.zero_point, (1.0, 1.0), atol=1e-2)
        dialog.apply_zero_button.click()
        self.app.processEvents()
        # 原位定标：再次应用零点仍不新增数据源。
        sources = list(workspace.list_sources())
        self.assertEqual(len(sources), 1)
        second_axes = self.axes_by_role(data, sources[0].source_id)
        expected_zero = set_momentum_zero(expected.x, expected.y, dialog.zero_point)
        np.testing.assert_allclose(second_axes["X"].values, expected_zero[0])
        np.testing.assert_allclose(second_axes["Y"].values, expected_zero[1])
        # 直接 set_applied 维持既有 API（接受快照）
        refreshed = self.plugin.runtime.last_snapshot
        dialog.set_applied(True, "重新应用", snapshot=refreshed)
        self.assertTrue(dialog.save_button.isEnabled())

    # ------------------------------------------------------------------ 对话框（能量）
    def test_energy_dialog_snapshot_flow_reference_lines_apply_and_zero(self):
        workspace, data, _canvas, _shell = self.boot()
        fixture, source_id = self.load_source(data)
        snapshot = self.source_snapshot(workspace, data, source_id)
        dialog = self.plugin.runtime.open_energy_dialog(snapshot=snapshot)
        self.app.processEvents()
        dialog.canvas.draw()
        self.app.processEvents()
        self.assertEqual(dialog.plane, "XZ")
        self.assertEqual(dialog.current_slice.shape, (5, 4))
        self.assertEqual(dialog.unit_edit.text(), "eV")
        dialog.plane_combo.setCurrentText("YZ")
        self.app.processEvents()
        self.assertEqual(dialog.plane, "YZ")
        self.assertEqual(dialog.current_slice.shape, (5, 3))
        dialog.plane_combo.setCurrentText("XZ")
        self.app.processEvents()
        dialog.set_reference_index(1.0)
        dialog.set_second_index(3.0)
        dialog.set_zero_index(2.0)
        self.assertEqual(dialog.reference_index, 1.0)
        self.assertEqual(dialog.second_index, 3.0)
        self.assertEqual(dialog.zero_index, 2.0)
        dialog.spacing_input.setValue(0.5)
        dialog.apply_button.click()
        self.app.processEvents()
        self.assertTrue(dialog._applied)
        self.assertTrue(dialog.save_button.isEnabled())
        # 第 4 阶段裁定：定标默认原位应用——数据源数量不变，坐标在原源上更新。
        sources = list(workspace.list_sources())
        self.assertEqual(len(sources), 1)
        self.assertEqual(sources[0].source_id, source_id)
        expected = calibrate_energy_axis(
            fixture["E"], 1.0, 3.0, 0.5, unit="eV", zero_index=2.0
        )
        new_axes = self.axes_by_role(data, sources[0].source_id)
        np.testing.assert_allclose(new_axes["E"].values, expected.energy)
        self.assertEqual(new_axes["E"].unit, "eV")
        self.assertEqual(dialog.snapshot.source_id, sources[0].source_id)
        np.testing.assert_allclose(dialog.energy, expected.energy)
        # 仅应用零点
        dialog.set_zero_index(1.0)
        dialog.apply_zero_button.click()
        self.app.processEvents()
        # 原位定标：再次应用零点仍不新增数据源。
        sources = list(workspace.list_sources())
        self.assertEqual(len(sources), 1)
        second_axes = self.axes_by_role(data, sources[0].source_id)
        np.testing.assert_allclose(
            second_axes["E"].values, set_energy_zero(expected.energy, 1.0)
        )
        self.assertEqual(second_axes["E"].unit, "eV")
        # 点击“图上选线”后点击画布设置零点
        dialog.zero_button.click()
        self.assertTrue(dialog.zero_button.isChecked())
        physical_zero = float(dialog.core.logical_to_physical("E", 2.0, clamp=False))
        dialog._on_canvas_press(
            SimpleNamespace(button=1, inaxes=dialog.axes, xdata=0.0, ydata=physical_zero)
        )
        self.assertFalse(dialog.zero_button.isChecked())
        np.testing.assert_allclose(dialog.zero_index, 2.0, atol=1e-2)

    # ------------------------------------------------------------------ Agent 工具
    def test_agent_tool_handlers_calibrate_and_export(self):
        workspace, data, _canvas, _shell = self.boot()
        fixture, source_id = self.load_source(data)
        snapshot = self.source_snapshot(workspace, data, source_id)
        tools = {
            getattr(item, "tool_id", ""): item
            for item in self.ctx.contributions(EXT_AGENT_TOOLS)
            if str(getattr(item, "tool_id", "")).startswith("builtin.calibration:")
        }
        momentum = tools["builtin.calibration:momentum_calibration"].handler(
            {
                "point_a": [0.0, 0.0],
                "point_b": [1.0, 2.0],
                "target_distance": 2.0,
                "unit": "Å⁻¹",
                "zero_point": [1.0, 1.0],
            }
        )
        self.assertTrue(momentum.get("ok"), momentum)
        # 第 4 阶段裁定：默认原位定标，返回的仍是原数据源。
        self.assertEqual(momentum.get("source_id"), source_id)
        energy = tools["builtin.calibration:energy_calibration"].handler(
            {
                "reference_index": 1.0,
                "second_index": 3.0,
                "target_spacing": 0.3,
                "unit": "eV",
            }
        )
        self.assertTrue(energy.get("ok"), energy)
        zero = tools["builtin.calibration:energy_zero"].handler({"zero_index": 2.0})
        self.assertTrue(zero.get("ok"), zero)
        target_path = self.tmp_root / "agent_calibrated.npz"
        exported = tools["builtin.calibration:export_calibrated"].handler(
            {"path": str(target_path)}
        )
        self.assertTrue(exported.get("ok"), exported)
        self.assertTrue(target_path.is_file())
        bad = tools["builtin.calibration:momentum_calibration"].handler(
            {"point_a": [0.0], "point_b": [1.0, 2.0], "target_distance": 1.0}
        )
        self.assertFalse(bad.get("ok"))
        self.assertEqual(bad.get("code"), ErrorCode.INVALID_PARAMS.value)
        bad_export = tools["builtin.calibration:export_calibrated"].handler({})
        self.assertFalse(bad_export.get("ok"))

    # ------------------------------------------------------------------ 对话框直接构造（DataSnapshot）
    def test_dialogs_construct_directly_from_data_snapshot(self):
        from bandscope.builtin.calibration.dialogs import (
            EnergyCalibrationDialog,
            MomentumCalibrationDialog,
        )

        workspace, data, _canvas, _shell = self.boot()
        fixture, source_id = self.load_source(data)
        snapshot = self.source_snapshot(workspace, data, source_id)
        momentum_dialog = MomentumCalibrationDialog(snapshot, energy_index=1, scan_index=1)
        self.assertEqual(momentum_dialog.raw_data.shape, fixture["data"].shape)
        self.assertEqual(momentum_dialog.energy_index, 1)
        self.assertEqual(momentum_dialog.scan_index, 1)
        self.assertEqual(
            momentum_dialog.image.get_array().shape, (fixture["data"].shape[1], fixture["data"].shape[0])
        )
        energy_dialog = EnergyCalibrationDialog(snapshot, plane="XZ", normal_index=1, scan_index=1)
        self.assertEqual(energy_dialog.plane, "XZ")
        self.assertEqual(energy_dialog.normal_index, 1)
        self.assertEqual(energy_dialog.scan_index, 1)
        self.assertEqual(
            energy_dialog.current_slice.shape,
            (fixture["data"].shape[2], fixture["data"].shape[0]),
        )
        momentum_dialog.close()
        energy_dialog.close()

    # ------------------------------------------------------------------ 命令重注册与页内写回
    def test_commands_survive_hot_reload_and_calibration_page_writeback(self):
        workspace, data, _canvas, shell = self.boot()
        _fixture, source_id = self.load_source(data)
        home_receipt = workspace.create_page(
            "builtin:home",
            source_id=source_id,
            params={"frame_index": 0},
            title="主页",
            open_view=True,
            activate=True,
        )
        self.assertTrue(home_receipt.ok, home_receipt.message)
        page = workspace.get_page(home_receipt.page_id)
        snapshot = data.capture_view_data(page_id=page.page_id, scope="source_raw")
        page_ids_before = [item.page_id for item in workspace.list_pages(source_id)]
        outcome = self.plugin.runtime.apply_momentum(
            (0.0, 0.0), (1.0, 2.0), 2.0, "Å⁻¹", snapshot=snapshot
        )
        self.assertTrue(outcome.get("ok"), outcome)
        # 默认原位定标：活动源、活动页与页面树保持不变
        self.assertEqual(outcome.get("mode"), "in_place")
        self.assertEqual(outcome.get("source_id"), source_id)
        self.assertEqual(len(list(data.list_sources())), 1)
        self.assertEqual(str(workspace.active_source_id()), source_id)
        self.assertEqual(str(workspace.active_page().page_id), str(page.page_id))
        self.assertEqual(
            [item.page_id for item in workspace.list_pages(source_id)], page_ids_before
        )
        # 应用定标经工作区契约 update_page_params 写回当前（且仅当前）页面参数
        updated_page = workspace.get_page(page.page_id)
        record = updated_page.provenance["params"].get("calibration_applied")
        self.assertIsInstance(record, dict, updated_page.provenance["params"])
        self.assertEqual(record.get("kind"), "momentum")
        self.assertEqual(record.get("origin_source_id"), source_id)
        self.assertEqual(record.get("calibrated_source_id"), source_id)
        self.assertEqual(record.get("calibrated_source_id"), outcome.get("source_id"))
        # 热重载后内核事件触发命令重注册
        reload_receipt = self.runtime.reload_plugin("builtin.calibration")
        self.assertTrue(
            getattr(reload_receipt, "ok", False),
            reload_receipt.to_dict() if hasattr(reload_receipt, "to_dict") else reload_receipt,
        )
        process_events(self.app, rounds=2)
        self.assertIsNotNone(self.runtime.active_instance("builtin.calibration"))
        opened = shell.execute_command("builtin.calibration:open_momentum_dialog")
        self.assertNotEqual(opened.code, "unknown_command")
        dialog = getattr(opened, "result", None)
        if dialog is not None and hasattr(dialog, "close"):
            try:
                dialog.close()
            except Exception:
                pass
        # 停用后命令释放
        self.assertTrue(self.runtime.deactivate_plugin("builtin.calibration"))
        process_events(self.app, rounds=2)
        gone = shell.execute_command("builtin.calibration:open_momentum_dialog")
        self.assertFalse(gone.ok)
        self.assertEqual(gone.code, "unknown_command")

    # ------------------------------------------------------------------ 迁自 1.x 对话框回归（快照化）
    def _momentum_dialog(self, snapshot, **kwargs):
        from bandscope.builtin.calibration.dialogs import MomentumCalibrationDialog

        dialog = MomentumCalibrationDialog(snapshot, **kwargs)
        dialog.show()
        self.app.processEvents()
        dialog.canvas.draw()
        self.app.processEvents()
        self.addCleanup(dialog.close)
        self.addCleanup(dialog.deleteLater)
        return dialog

    def _energy_dialog(self, snapshot, **kwargs):
        from bandscope.builtin.calibration.dialogs import EnergyCalibrationDialog

        dialog = EnergyCalibrationDialog(snapshot, **kwargs)
        dialog.show()
        self.app.processEvents()
        dialog.canvas.draw()
        self.app.processEvents()
        self.addCleanup(dialog.close)
        self.addCleanup(dialog.deleteLater)
        return dialog

    def _press_momentum_point(self, dialog, point):
        x = float(dialog.core.logical_to_physical("X", point[0], clamp=False))
        y = float(dialog.core.logical_to_physical("Y", point[1], clamp=False))
        dialog._on_canvas_press(
            SimpleNamespace(button=1, inaxes=dialog.axes, xdata=x, ydata=y)
        )
        self.app.processEvents()

    def _press_energy_index(self, dialog, logical_index):
        dialog._on_canvas_press(
            SimpleNamespace(
                button=1,
                inaxes=dialog.axes,
                xdata=0.0,
                ydata=dialog._physical_energy(logical_index),
            )
        )
        self.app.processEvents()

    def test_momentum_dialog_slice_controls_undo_clear_and_preview(self):
        from bandscope.ui.dual_range_slider import DualRangeSlider

        workspace, data, _canvas, _shell = self.boot()
        fixture, source_id = self.load_source(data)
        snapshot = self.source_snapshot(workspace, data, source_id)
        dialog = self._momentum_dialog(snapshot, energy_index=1, scan_index=1)
        raw = np.asarray(dialog.raw_data)
        self.assertEqual(dialog.energy_index, 1)
        self.assertEqual(dialog.scan_index, 1)
        self.assertEqual(dialog.unit_edit.text(), "Å⁻¹")
        self.assertIn("eV", dialog.energy_value_label.text())
        self.assertIn("fs", dialog.scan_value_label.text())
        np.testing.assert_array_equal(dialog.image.get_array(), raw[:, :, 1, 1].T)
        self.assertIsInstance(dialog.energy_slider, DualRangeSlider)
        self.assertIsInstance(dialog.scan_slider, DualRangeSlider)
        for slider, index in ((dialog.energy_slider, 1), (dialog.scan_slider, 1)):
            self.assertEqual(slider.value(), index)
            self.assertTrue(slider.interval.locked)
            self.assertEqual(slider.interval.length, 0.0)
            self.assertTrue(slider.lock_badge.isVisible())
            self.assertFalse(hasattr(slider, "input_length"))
        self.assertFalse(hasattr(dialog, "colorbar"))
        self.assertEqual(len(dialog.figure.axes), 1)
        self.assertEqual(dialog.image.get_cmap().name, "magma")
        self.assertIn("区间中心", dialog.subtitle_label.text())

        # 选点、替换 P2、撤销与清空
        self._press_momentum_point(dialog, (1, 2))
        np.testing.assert_allclose(dialog.point_a, (1.0, 2.0), atol=1e-6)
        self.assertIsNone(dialog.point_b)
        self._press_momentum_point(dialog, (3, 0))
        np.testing.assert_allclose(dialog.point_b, (3.0, 0.0), atol=1e-6)
        self.assertEqual(len(dialog._selection_line.get_xdata()), 2)
        self.assertEqual(len(dialog._markers.get_offsets()), 2)
        self._press_momentum_point(dialog, (2, 1))
        np.testing.assert_allclose(dialog.point_a, (1.0, 2.0), atol=1e-6)
        np.testing.assert_allclose(dialog.point_b, (2.0, 1.0), atol=1e-6)
        self.assertIn("P2", dialog.point_b_label.text())
        self.assertNotIn("尚未选择", dialog.point_b_label.text())
        dialog.undo_button.click()
        np.testing.assert_allclose(dialog.point_a, (1.0, 2.0), atol=1e-6)
        self.assertIsNone(dialog.point_b)
        self.assertEqual(len(dialog._selection_line.get_xdata()), 0)
        dialog.undo_button.click()
        self.assertIsNone(dialog.point_a)
        self.assertFalse(dialog.undo_button.isEnabled())
        self.assertFalse(dialog.clear_button.isEnabled())
        self._press_momentum_point(dialog, (0, 0))
        self._press_momentum_point(dialog, (3, 2))
        dialog.clear_button.click()
        self.assertIsNone(dialog.point_a)
        self.assertIsNone(dialog.point_b)
        self.assertEqual(len(dialog._markers.get_offsets()), 0)

        # 切片滑条切换预览帧且保留已选逻辑点
        self._press_momentum_point(dialog, (1, 2))
        dialog.energy_slider.setValue(0)
        self.app.processEvents()
        np.testing.assert_array_equal(dialog.image.get_array(), raw[:, :, 0, 1].T)
        np.testing.assert_allclose(dialog.point_a, (1.0, 2.0), atol=1e-6)
        dialog.scan_slider.setValue(0)
        self.app.processEvents()
        np.testing.assert_array_equal(dialog.image.get_array(), raw[:, :, 0, 0].T)
        np.testing.assert_allclose(dialog.point_a, (1.0, 2.0), atol=1e-6)

    def test_momentum_slice_slider_center_popup_keeps_length(self):
        from bandscope.builtin.calibration.dialogs import CalibrationSliceSlider

        slider = CalibrationSliceSlider("E", np.linspace(-1.0, 1.0, 11), index=5)
        self.addCleanup(slider.coordinate_popup.close)
        self.addCleanup(slider.deleteLater)
        slider.show()
        self.app.processEvents()
        slider.lock_badge.click()
        self.app.processEvents()
        self.assertFalse(slider.interval.locked)
        slider.interval.set_low(-0.5)
        slider.interval.set_up(0.5)
        slider.sync(slider.space, slider.interval)
        self.assertTrue(slider._has_center_handle())
        changes = []
        values = []
        slider.intervalChanged.connect(lambda: changes.append(True))
        slider.valueChanged.connect(values.append)
        slider._show_popup("center")
        popup = slider.coordinate_popup
        self.assertTrue(popup.isVisible())
        self.assertAlmostEqual(popup.value_edit.value(), slider.interval.center, delta=1e-3)
        self.assertIn("中心", popup.value_edit.accessibleName())
        popup.value_edit.setValue(0.2)
        popup.value_edit.editingFinished.emit()
        self.assertAlmostEqual(slider.interval.center, 0.2)
        self.assertAlmostEqual(slider.interval.length, 1.0)
        self.assertAlmostEqual(slider.interval.low, -0.3)
        self.assertAlmostEqual(slider.interval.up, 0.7)
        self.assertEqual(changes, [True])
        self.assertEqual(values, [6])
        self.assertFalse(popup.isVisible())
        slider.close()

    def test_momentum_dialog_zero_selection_and_zero_only_signal(self):
        workspace, data, _canvas, _shell = self.boot()
        _fixture, source_id = self.load_source(data)
        snapshot = self.source_snapshot(workspace, data, source_id)
        dialog = self._momentum_dialog(snapshot)
        zero_applies = []
        calibration_applies = []
        dialog.zero_apply_requested.connect(lambda point: zero_applies.append(point))
        dialog.apply_requested.connect(lambda *args: calibration_applies.append(args))
        self.assertIsNone(dialog.zero_point)
        self.assertFalse(dialog._zero_marker.get_visible())
        self.assertFalse(dialog.apply_zero_button.isEnabled())

        dialog.zero_button.click()
        self.assertTrue(dialog.zero_button.isChecked())
        self._press_momentum_point(dialog, (1.0, 1.5))
        self.assertFalse(dialog.zero_button.isChecked())
        np.testing.assert_allclose(dialog.zero_point, (1.0, 1.5), atol=1e-6)
        self.assertIsNone(dialog.point_a)
        self.assertTrue(dialog._zero_marker.get_visible())
        self.assertTrue(dialog.clear_zero_button.isEnabled())
        self.assertIn("K0", dialog.zero_value_label.text())
        self.assertTrue(dialog.apply_zero_button.isEnabled())
        dialog.apply_zero_button.click()
        self.assertEqual(len(zero_applies), 1)
        np.testing.assert_allclose(zero_applies[0], (1.0, 1.5), atol=1e-6)
        self.assertEqual(calibration_applies, [])
        self.assertIn("保留当前定标比例", dialog.status_label.text())
        # 选零后继续选点不改变零位
        self._press_momentum_point(dialog, (0, 0))
        np.testing.assert_allclose(dialog.point_a, (0.0, 0.0), atol=1e-6)
        np.testing.assert_allclose(dialog.zero_point, (1.0, 1.5), atol=1e-6)
        dialog.clear_zero_button.click()
        self.assertIsNone(dialog.zero_point)
        self.assertFalse(dialog._zero_marker.get_visible())
        self.assertFalse(dialog.apply_zero_button.isEnabled())

    def test_momentum_dialog_apply_contract_invalidation_and_coincident(self):
        workspace, data, _canvas, _shell = self.boot()
        _fixture, source_id = self.load_source(data)
        snapshot = self.source_snapshot(workspace, data, source_id)
        dialog = self._momentum_dialog(snapshot)
        applies = []
        saves = []
        dialog.apply_requested.connect(lambda *args: applies.append(args))
        dialog.save_requested.connect(lambda: saves.append(True))
        self.assertFalse(dialog.save_button.isEnabled())
        dialog.apply_button.click()
        self.assertEqual(applies, [])

        self._press_momentum_point(dialog, (0, 0))
        self._press_momentum_point(dialog, (3, 2))
        np.testing.assert_allclose(dialog.point_a, (0.0, 0.0), atol=1e-6)
        np.testing.assert_allclose(dialog.point_b, (3.0, 2.0), atol=1e-6)
        result = dialog._calibration()
        self.assertAlmostEqual(
            dialog.distance_input.value(), result.source_distance, delta=1e-4
        )
        self.assertIn(f"{result.source_distance:.7g}", dialog.source_distance_label.text())
        self.assertEqual(dialog.scale_label.text(), "1 ×")
        dialog.distance_input.setValue(12.5)
        dialog.unit_edit.setText("1/Å")
        dialog.apply_button.click()
        self.assertEqual(len(applies), 1)
        point_a, point_b, target, unit = applies[0]
        np.testing.assert_allclose(point_a, dialog.point_a, atol=1e-6)
        np.testing.assert_allclose(point_b, dialog.point_b, atol=1e-6)
        self.assertEqual((target, unit), (12.5, "1/Å"))
        self.assertFalse(dialog.save_button.isEnabled())
        dialog.set_applied(False, "应用未成功")
        self.assertFalse(dialog.save_button.isEnabled())
        self.assertEqual(dialog.status_label.text(), "应用未成功")
        dialog.apply_button.click()
        self.assertEqual(len(applies), 2)
        dialog.set_applied(True)
        self.assertTrue(dialog.save_button.isEnabled())
        dialog.save_button.click()
        self.assertEqual(saves, [True])
        dialog.set_saved(True, "已写入测试路径")
        self.assertEqual(dialog.status_label.text(), "已写入测试路径")
        self.assertTrue(dialog.save_button.isEnabled())
        dialog.set_saved(False)
        self.assertTrue(dialog.save_button.isEnabled())

        changes = (
            ("point", lambda: self._press_momentum_point(dialog, (2, 1))),
            ("zero", lambda: (dialog.zero_button.click(), self._press_momentum_point(dialog, (1, 1)))),
            ("distance", lambda: dialog.distance_input.setValue(7.0)),
            ("unit", lambda: dialog.unit_edit.setText("nm⁻¹")),
            ("energy", lambda: dialog.energy_slider.setValue(1)),
            ("scan", lambda: dialog.scan_slider.setValue(1)),
        )
        for name, change in changes:
            with self.subTest(change=name):
                dialog.set_applied(True)
                self.assertTrue(dialog.save_button.isEnabled())
                change()
                self.app.processEvents()
                self.assertFalse(dialog.save_button.isEnabled())
                self.assertIn("重新应用", dialog.status_label.text())

        # 重合两点：拒绝且不发应用信号
        coincident = self._momentum_dialog(snapshot)
        emitted = []
        coincident.apply_requested.connect(lambda *args: emitted.append(args))
        self._press_momentum_point(coincident, (1, 1))
        coincident._points.append(coincident.point_a)
        coincident._refresh_points()
        coincident.apply_button.click()
        self.assertEqual(emitted, [])
        self.assertFalse(coincident.save_button.isEnabled())
        self.assertTrue(coincident.status_label.text())

    def test_momentum_dialog_missing_unit_suggestion_and_theme(self):
        from matplotlib.colors import to_hex
        from bandscope.ui import theme

        workspace, data, _canvas, _shell = self.boot()
        _fixture, source_id = self.load_source(data)
        snapshot = self.source_snapshot(workspace, data, source_id)
        axes = list(snapshot.axes)
        axes[0] = dataclasses.replace(axes[0], unit="")
        axes[1] = dataclasses.replace(axes[1], unit="")
        bare = dataclasses.replace(snapshot, axes=tuple(axes))
        bare_dialog = self._momentum_dialog(bare)
        self.assertEqual(bare_dialog.unit_edit.text(), "Å⁻¹")
        bare_dialog.close()

        previous = theme.current_theme()
        dialog = self._momentum_dialog(snapshot)
        try:
            for name in ("dark", "light"):
                theme.set_theme(name)
                self.app.processEvents()
                self.assertEqual(
                    to_hex(dialog.figure.get_facecolor()).upper(), theme.BG_1.upper()
                )
                self.assertIn(theme.BG_2, dialog.styleSheet())
                self.assertEqual(dialog.point_hint_label.styleSheet(), theme.field_label_qss())
                self.assertEqual(dialog.title_label.styleSheet(), theme.card_title_qss())
                for axis_label in (dialog.axes.xaxis.label, dialog.axes.yaxis.label):
                    self.assertEqual(
                        to_hex(axis_label.get_color()).upper(), theme.TEXT_2.upper()
                    )
                self.assertEqual(
                    to_hex(dialog.axes.spines["bottom"].get_edgecolor()).upper(),
                    theme.BORDER_HEX.upper(),
                )
        finally:
            theme.set_theme(previous)
            self.app.processEvents()

    def test_energy_dialog_slice_plane_flip_and_sliders(self):
        from bandscope.ui.dual_range_slider import DualRangeSlider
        import matplotlib.patheffects as path_effects

        workspace, data, _canvas, _shell = self.boot()
        fixture, source_id = self.load_source(data)
        snapshot = self.source_snapshot(workspace, data, source_id)
        dialog = self._energy_dialog(snapshot, normal_index=1, scan_index=1)
        raw = np.asarray(dialog.raw_data)
        self.assertEqual(dialog.plane, "XZ")
        self.assertEqual(dialog.normal_axis, "Y")
        self.assertEqual(dialog.normal_index, 1)
        self.assertEqual(dialog.scan_index, 1)
        np.testing.assert_array_equal(dialog.image.get_array(), raw[:, 1, :, 1].T)
        self.assertEqual(dialog.unit_edit.text(), "eV")
        for slider in (dialog.normal_slider, dialog.scan_slider):
            self.assertIsInstance(slider, DualRangeSlider)
            self.assertTrue(slider.interval.locked)
            self.assertEqual(slider.interval.length, 0.0)
            self.assertTrue(slider.lock_badge.isVisible())
            self.assertFalse(hasattr(slider, "input_length"))
        self.assertFalse(hasattr(dialog, "colorbar"))
        self.assertEqual(len(dialog.figure.axes), 1)
        self.assertEqual(dialog.image.get_cmap().name, "magma")
        self.assertIn("不做区间平均或求和", dialog.slice_hint_label.text())
        for line, annotation in (
            (dialog.reference_line, dialog.reference_annotation),
            (dialog.second_line, dialog.second_annotation),
        ):
            self.assertEqual(line.get_linestyle(), "--")
            self.assertLess(line.get_xdata()[0], 0.0)
            self.assertGreater(line.get_xdata()[-1], 1.0)
            self.assertTrue(
                any(
                    isinstance(effect, path_effects.withStroke)
                    for effect in line.get_path_effects()
                )
            )
            self.assertIs(annotation.get_transform(), dialog.axes.transAxes)

        # 平面切换、切片滑条与翻转不改变强度数据
        original = np.array(fixture["data"], copy=True)
        dialog.plane_combo.setCurrentText("YZ")
        self.app.processEvents()
        self.assertEqual(dialog.plane, "YZ")
        self.assertEqual(dialog.normal_axis, "X")
        np.testing.assert_array_equal(dialog.image.get_array(), raw[1, :, :, 1].T)
        dialog.normal_slider.setValue(2)
        dialog.scan_slider.setValue(0)
        self.app.processEvents()
        np.testing.assert_array_equal(dialog.image.get_array(), raw[2, :, :, 0].T)
        dialog.plane_combo.setCurrentText("XZ")
        self.app.processEvents()
        self.assertEqual(dialog.normal_index, 1)
        np.testing.assert_array_equal(dialog.image.get_array(), raw[:, 1, :, 0].T)
        before = np.asarray(dialog.image.get_array()).copy()
        dialog.flip_checkbox.setChecked(True)
        self.app.processEvents()
        self.assertTrue(dialog.axes.yaxis_inverted())
        np.testing.assert_array_equal(dialog.image.get_array(), before)
        dialog.flip_checkbox.setChecked(False)
        self.app.processEvents()
        self.assertFalse(dialog.axes.yaxis_inverted())
        np.testing.assert_array_equal(np.asarray(dialog.raw_data), original)

    def test_energy_dialog_zero_only_fractional_reverse_and_coincident(self):
        workspace, data, _canvas, _shell = self.boot()
        fixture, source_id = self.load_source(data)
        snapshot = self.source_snapshot(workspace, data, source_id)
        dialog = self._energy_dialog(snapshot)
        zero_applies = []
        calibration_applies = []
        dialog.zero_apply_requested.connect(lambda index: zero_applies.append(index))
        dialog.apply_requested.connect(lambda *args: calibration_applies.append(args))
        self.assertIsNone(dialog.zero_index)
        self.assertFalse(dialog.zero_line.get_visible())
        self.assertFalse(dialog.apply_zero_button.isEnabled())

        # 仅应用零点：忽略不重合的参考线与目标间距
        reference = dialog.reference_index
        second = dialog.second_index
        dialog.set_second_index(dialog.reference_index)
        dialog.spacing_input.setValue(7.0)
        dialog.zero_button.click()
        self.assertTrue(dialog.zero_button.isChecked())
        self._press_energy_index(dialog, 2.25)
        self.assertFalse(dialog.zero_button.isChecked())
        self.assertAlmostEqual(dialog.zero_index, 2.25, delta=0.04)
        self.assertTrue(dialog.zero_line.get_visible())
        self.assertTrue(dialog.zero_handle.get_visible())
        self.assertTrue(dialog.clear_zero_button.isEnabled())
        self.assertIn("E0", dialog.zero_value_label.text())
        self.assertEqual(dialog.reference_index, dialog.second_index)
        self.assertTrue(dialog.apply_zero_button.isEnabled())
        dialog.apply_zero_button.click()
        self.assertEqual(len(zero_applies), 1)
        self.assertAlmostEqual(zero_applies[0], 2.25, delta=0.04)
        self.assertEqual(calibration_applies, [])
        self.assertIn("保留当前定标比例", dialog.status_label.text())
        dialog.clear_zero_button.click()
        self.assertIsNone(dialog.zero_index)
        self.assertFalse(dialog.zero_line.get_visible())
        self.assertFalse(dialog.clear_zero_button.isEnabled())
        self.assertFalse(dialog.apply_zero_button.isEnabled())

        # 分数逻辑索引：均匀只读能量轴与信号
        dialog.set_reference_index(1.5)
        dialog.set_second_index(4.0)
        dialog.spacing_input.setValue(0.25)
        dialog.unit_edit.setText("meV")
        result = dialog._calibration()
        expected = (np.arange(fixture["data"].shape[2], dtype=np.float64) - 1.5) * 0.25 / 2.5
        np.testing.assert_allclose(result.energy, expected)
        self.assertFalse(result.energy.flags.writeable)
        self.assertEqual(result.source_spacing, 2.5)
        self.assertEqual(result.target_spacing, 0.25)
        self.assertAlmostEqual(result.scale, 0.1)
        self.assertIn("2.5", dialog.source_spacing_label.text())
        self.assertIn("0.1", dialog.scale_label.text())
        dialog.apply_button.click()
        self.assertEqual(calibration_applies, [(1.5, 4.0, 0.25, "meV")])
        self.assertFalse(dialog.save_button.isEnabled())

        # 反向参考线顺序保留带符号能量方向
        dialog.set_reference_index(4.0)
        dialog.set_second_index(1.0)
        dialog.spacing_input.setValue(0.5)
        reversed_result = dialog._calibration()
        expected_reversed = (
            np.arange(fixture["data"].shape[2], dtype=np.float64) - 4.0
        ) * 0.5 / -3.0
        np.testing.assert_allclose(reversed_result.energy, expected_reversed)
        self.assertLess(reversed_result.scale, 0.0)

        # 重合参考线：拒绝且不发应用信号
        coincident = self._energy_dialog(snapshot)
        emitted = []
        coincident.apply_requested.connect(lambda *args: emitted.append(args))
        coincident.set_second_index(coincident.reference_index)
        coincident.apply_button.click()
        self.assertEqual(emitted, [])
        self.assertFalse(coincident.save_button.isEnabled())
        self.assertTrue(coincident.status_label.text())
        self.assertEqual(coincident.source_spacing_label.text(), "–")


    def test_energy_dialog_drags_lines_before_and_after_flip(self):
        workspace, data, _canvas, _shell = self.boot()
        _fixture, source_id = self.load_source(data)
        snapshot = self.source_snapshot(workspace, data, source_id)
        dialog = self._energy_dialog(snapshot)

        def drag(name, target_index):
            current = {
                "reference": dialog.reference_index,
                "second": dialog.second_index,
                "zero": dialog.zero_index,
            }[name]
            x0, y0 = dialog._line_transform.transform(
                (0.5, dialog._physical_energy(current))
            )
            x1, y1 = dialog._line_transform.transform(
                (0.5, dialog._physical_energy(target_index))
            )
            dialog._on_canvas_press(
                SimpleNamespace(
                    button=1, inaxes=dialog.axes, x=x0, y=y0,
                    xdata=0.0, ydata=dialog._physical_energy(current),
                )
            )
            dialog._on_canvas_motion(
                SimpleNamespace(
                    button="none", inaxes=dialog.axes, x=x1, y=y1,
                    xdata=0.0, ydata=dialog._physical_energy(target_index),
                )
            )
            dialog._on_canvas_release(
                SimpleNamespace(
                    button=1, inaxes=dialog.axes, x=x1, y=y1,
                    xdata=0.0, ydata=dialog._physical_energy(target_index),
                )
            )
            self.app.processEvents()

        drag("reference", 2.25)
        self.assertAlmostEqual(dialog.reference_index, 2.25, delta=0.04)
        self.assertIn("逻辑 2.2", dialog.reference_value_label.text())
        dialog.flip_checkbox.setChecked(True)
        self.app.processEvents()
        dialog.canvas.draw()
        self.app.processEvents()
        drag("second", 0.5)
        self.assertAlmostEqual(dialog.second_index, 0.5, delta=0.04)
        self.assertTrue(dialog.axes.yaxis_inverted())
        self.assertNotEqual(dialog.reference_index, dialog.second_index)

    def test_energy_dialog_apply_save_invalidation_adopt_and_theme(self):
        from matplotlib.colors import to_hex
        from bandscope.ui import theme

        workspace, data, _canvas, _shell = self.boot()
        fixture, source_id = self.load_source(data)
        snapshot = self.source_snapshot(workspace, data, source_id)
        dialog = self._energy_dialog(snapshot, normal_index=1, scan_index=1)
        applies = []
        saves = []
        dialog.apply_requested.connect(lambda *args: applies.append(args))
        dialog.save_requested.connect(lambda: saves.append(True))
        dialog.set_applied(True)
        self.assertTrue(dialog.save_button.isEnabled())
        dialog.save_button.click()
        self.assertEqual(saves, [True])
        dialog.set_saved(True, "已写入测试路径")
        self.assertEqual(dialog.status_label.text(), "已写入测试路径")
        self.assertTrue(dialog.save_button.isEnabled())

        changes = (
            ("reference", lambda: dialog.set_reference_index(1.25)),
            ("second", lambda: dialog.set_second_index(3.5)),
            ("zero", lambda: (dialog.zero_button.click(), self._press_energy_index(dialog, 2.25))),
            ("spacing", lambda: dialog.spacing_input.setValue(2.0)),
            ("unit", lambda: dialog.unit_edit.setText("meV")),
            ("plane", lambda: dialog.plane_combo.setCurrentText("YZ")),
            ("normal", lambda: dialog.normal_slider.setValue(2)),
            ("scan", lambda: dialog.scan_slider.setValue(0)),
            ("flip", lambda: dialog.flip_checkbox.setChecked(True)),
        )
        for name, change in changes:
            with self.subTest(change=name):
                dialog.set_applied(True)
                self.assertTrue(dialog.save_button.isEnabled())
                change()
                self.app.processEvents()
                self.assertFalse(dialog.save_button.isEnabled())
                self.assertIn("重新应用", dialog.status_label.text())

        # 成功应用后采纳新快照坐标且不改原始数据
        adopt = self._energy_dialog(snapshot, normal_index=1, scan_index=1)
        adopt.set_reference_index(1.0)
        adopt.set_second_index(4.0)
        adopt.spacing_input.setValue(0.3)
        adopt.unit_edit.setText("meV")
        result = adopt._calibration()
        axes = list(snapshot.axes)
        axes[2] = dataclasses.replace(axes[2], values=result.energy, unit="meV")
        calibrated = dataclasses.replace(snapshot, axes=tuple(axes))
        old_mesh = adopt.image
        adopt.set_applied(False, "尚未应用", snapshot=calibrated)
        np.testing.assert_array_equal(adopt.energy, np.asarray(snapshot.axes[2].values))
        self.assertIs(adopt.image, old_mesh)
        adopt.set_applied(True, snapshot=calibrated)
        np.testing.assert_array_equal(adopt.energy, result.energy)
        np.testing.assert_array_equal(adopt.raw_data, fixture["data"])
        self.assertIsNot(adopt.image, old_mesh)
        np.testing.assert_array_equal(adopt.image.get_array(), np.asarray(fixture["data"])[:, 1, :, 1].T)
        self.assertIn("E (meV)", adopt.axes.get_ylabel())
        self.assertTrue(adopt.save_button.isEnabled())
        # 重复应用时新间距按新快照坐标折算比例
        adopt.set_reference_index(1.0)
        adopt.set_second_index(4.0)
        adopt.spacing_input.setValue(0.6)
        self.assertAlmostEqual(float(adopt.scale_label.text().split()[0]), 0.2, places=4)

        # 固定操作区与主题切换
        self.assertIs(adopt.apply_button.parentWidget(), adopt.action_area)
        self.assertIs(adopt.apply_zero_button.parentWidget(), adopt.action_area)
        self.assertIs(adopt.save_button.parentWidget(), adopt.action_area)
        previous = theme.current_theme()
        try:
            for name in ("dark", "light"):
                theme.set_theme(name)
                self.app.processEvents()
                self.assertEqual(
                    to_hex(adopt.figure.get_facecolor()).upper(), theme.BG_1.upper()
                )
                self.assertIn(theme.BG_2, adopt.styleSheet())
                self.assertEqual(adopt.title_label.styleSheet(), theme.card_title_qss())
                for axis_label in (adopt.axes.xaxis.label, adopt.axes.yaxis.label):
                    self.assertEqual(
                        to_hex(axis_label.get_color()).upper(), theme.TEXT_2.upper()
                    )
                self.assertEqual(
                    to_hex(adopt.axes.spines["bottom"].get_edgecolor()).upper(),
                    theme.BORDER_HEX.upper(),
                )
                for annotation in (adopt.reference_annotation, adopt.second_annotation):
                    self.assertEqual(
                        to_hex(annotation.get_bbox_patch().get_facecolor()).upper(),
                        theme.BG_1.upper(),
                    )
        finally:
            theme.set_theme(previous)
            self.app.processEvents()



if __name__ == "__main__":
    unittest.main()
