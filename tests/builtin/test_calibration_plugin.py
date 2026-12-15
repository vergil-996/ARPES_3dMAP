# -*- coding: utf-8 -*-
"""builtin.calibration 2.0 插件验收：快照对话框、派生数据源、导出回读与 Agent 工具。"""
from __future__ import annotations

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
        self.assertEqual(
            set(slots),
            {
                "builtin.calibration:momentum_calibration",
                "builtin.calibration:energy_calibration",
            },
        )
        for item in slots.values():
            self.assertEqual(item.slot_id, "canvas.context_menu")
            self.assertEqual(item.anchor.relative_to, "anchor:ctx.axis_title")
            factory = item.action_factory
            self.assertIsNotNone(factory)
            self.assertIsNone(getattr(factory, "__self__", None))
            self.assertIsNone(getattr(factory, "__closure__", None))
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
            },
        )
        for tool in tools.values():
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

    # ------------------------------------------------------------------ 动量定标
    def test_momentum_and_zero_calibration_derive_new_source_and_keep_original(self):
        workspace, data, _canvas, _shell = self.boot()
        fixture, source_id = self.load_source(data)
        snapshot = self.source_snapshot(workspace, data, source_id)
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
        new_source_id = outcome["source_id"]
        self.assertNotEqual(new_source_id, source_id)
        self.assertEqual(outcome["calibration"]["kind"], "momentum")
        expected = calibrate_momentum_axes(
            fixture["kx"],
            fixture["ky"],
            point_a,
            point_b,
            target,
            unit="Å⁻¹",
            zero_point=zero_point,
        )
        new_axes = self.axes_by_role(data, new_source_id)
        np.testing.assert_allclose(new_axes["X"].values, expected.x)
        np.testing.assert_allclose(new_axes["Y"].values, expected.y)
        self.assertEqual(new_axes["X"].unit, "Å⁻¹")
        self.assertEqual(new_axes["Y"].unit, "Å⁻¹")
        np.testing.assert_allclose(new_axes["E"].values, fixture["E"])
        self.assertEqual(new_axes["E"].unit, "eV")
        # 数据体保持不变
        derived_snapshot = self.plugin.runtime.last_snapshot
        self.assertIsNotNone(derived_snapshot)
        self.assertEqual(derived_snapshot.source_id, new_source_id)
        np.testing.assert_array_equal(derived_snapshot.array, fixture["data"])
        self.assertEqual(derived_snapshot.scan is not None, True)
        self.assertEqual(derived_snapshot.scan.frame_count, fixture["data"].shape[3])
        # 原数据源保持不变
        original_axes = self.axes_by_role(data, source_id)
        np.testing.assert_allclose(original_axes["X"].values, fixture["kx"])
        np.testing.assert_allclose(original_axes["Y"].values, fixture["ky"])
        self.assertEqual(original_axes["X"].unit, "Å⁻¹")
        # 仅应用零点：基于派生后的快照继续平移，保留比例与单位
        zero_outcome = self.plugin.runtime.apply_momentum_zero(
            (1.0, 1.0), snapshot=derived_snapshot
        )
        self.assertTrue(zero_outcome.get("ok"), zero_outcome)
        second_axes = self.axes_by_role(data, zero_outcome["source_id"])
        expected_zero = set_momentum_zero(expected.x, expected.y, (1.0, 1.0))
        np.testing.assert_allclose(second_axes["X"].values, expected_zero[0])
        np.testing.assert_allclose(second_axes["Y"].values, expected_zero[1])
        self.assertEqual(second_axes["X"].unit, "Å⁻¹")
        self.assertEqual(second_axes["Y"].unit, "Å⁻¹")
        # 非法参数
        bad = self.plugin.runtime.apply_momentum(point_a, point_a, 1.0, snapshot=snapshot)
        self.assertFalse(bad.get("ok"))
        self.assertEqual(bad.get("code"), ErrorCode.INVALID_PARAMS.value)

    # ------------------------------------------------------------------ 能量定标
    def test_energy_and_zero_calibration_derive_new_source(self):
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
        )
        self.assertTrue(outcome.get("ok"), outcome)
        new_source_id = outcome["source_id"]
        expected = calibrate_energy_axis(
            fixture["E"],
            reference,
            second,
            spacing,
            unit="eV",
            zero_index=zero,
        )
        new_axes = self.axes_by_role(data, new_source_id)
        np.testing.assert_allclose(new_axes["E"].values, expected.energy)
        self.assertEqual(new_axes["E"].unit, "eV")
        np.testing.assert_allclose(new_axes["X"].values, fixture["kx"])
        np.testing.assert_allclose(new_axes["Y"].values, fixture["ky"])
        np.testing.assert_array_equal(
            self.plugin.runtime.last_snapshot.array, fixture["data"]
        )
        # 仅应用零点
        zero_outcome = self.plugin.runtime.apply_energy_zero(
            1.0, snapshot=self.plugin.runtime.last_snapshot
        )
        self.assertTrue(zero_outcome.get("ok"), zero_outcome)
        second_axes = self.axes_by_role(data, zero_outcome["source_id"])
        np.testing.assert_allclose(
            second_axes["E"].values, set_energy_zero(expected.energy, 1.0)
        )
        self.assertEqual(second_axes["E"].unit, "eV")
        # 非法参数
        for args in ((1.0, 1.0, 0.5), (0.0, 2.0, -1.0)):
            bad = self.plugin.runtime.apply_energy(*args, snapshot=snapshot)
            self.assertFalse(bad.get("ok"))
            self.assertEqual(bad.get("code"), ErrorCode.INVALID_PARAMS.value)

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
        sources = list(workspace.list_sources())
        self.assertEqual(len(sources), 2)
        new_source = sources[-1]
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
        sources = list(workspace.list_sources())
        self.assertEqual(len(sources), 3)
        second_axes = self.axes_by_role(data, sources[-1].source_id)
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
        sources = list(workspace.list_sources())
        self.assertEqual(len(sources), 2)
        expected = calibrate_energy_axis(
            fixture["E"], 1.0, 3.0, 0.5, unit="eV", zero_index=2.0
        )
        new_axes = self.axes_by_role(data, sources[-1].source_id)
        np.testing.assert_allclose(new_axes["E"].values, expected.energy)
        self.assertEqual(new_axes["E"].unit, "eV")
        self.assertEqual(dialog.snapshot.source_id, sources[-1].source_id)
        np.testing.assert_allclose(dialog.energy, expected.energy)
        # 仅应用零点
        dialog.set_zero_index(1.0)
        dialog.apply_zero_button.click()
        self.app.processEvents()
        sources = list(workspace.list_sources())
        self.assertEqual(len(sources), 3)
        second_axes = self.axes_by_role(data, sources[-1].source_id)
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
        self.assertNotEqual(momentum.get("source_id"), source_id)
        # 当前运行时 last_snapshot 为新派生源快照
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
        outcome = self.plugin.runtime.apply_momentum(
            (0.0, 0.0), (1.0, 2.0), 2.0, "Å⁻¹", snapshot=snapshot
        )
        self.assertTrue(outcome.get("ok"), outcome)
        # 应用定标经工作区契约 update_page_params 写回页面参数
        updated_page = workspace.get_page(page.page_id)
        record = updated_page.provenance["params"].get("calibration_applied")
        self.assertIsInstance(record, dict, updated_page.provenance["params"])
        self.assertEqual(record.get("kind"), "momentum")
        self.assertEqual(record.get("origin_source_id"), source_id)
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


if __name__ == "__main__":
    unittest.main()
