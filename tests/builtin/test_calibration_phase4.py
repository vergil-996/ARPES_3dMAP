# -*- coding: utf-8 -*-
"""阶段 4 定标回归：原位事务、几何重映射/回滚、未变换原始强度、上下文、单实例与入口。"""
from __future__ import annotations

import copy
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
from PyQt5.QtWidgets import QApplication, QDialog

from bandscope.builtin.calibration.runtime import COMMAND_APPLY_CALIBRATION, CalibrationRuntime
from bandscope.builtin.data.service import DataService
from bandscope.contracts.data import as_readonly
from bandscope.contracts.services import CORE_CANVAS, CORE_DATA, CORE_SHELL, CORE_WORKSPACE
from bandscope.core.crop_model import CropSelection
from bandscope.kernel.lifecycle import KernelRuntime
from bandscope.processing.energy_calibration import calibrate_energy_axis, set_energy_zero
from bandscope.processing.momentum_calibration import calibrate_momentum_axes, set_momentum_zero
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


def _mapped(old_values, new_values, value) -> float:
    old = np.asarray(old_values, dtype=float).reshape(-1)
    new = np.asarray(new_values, dtype=float).reshape(-1)
    index = int(np.argmin(np.abs(old - float(value))))
    return float(new[index])


class _Cancel:
    cancelled = False

    def cancel(self):
        return None

    def raise_if_cancelled(self):
        return None


def _selection_bounds(fixture, ranges) -> tuple:
    bounds = []
    for key, (low, high) in zip(("kx", "ky", "E"), ranges):
        values = np.asarray(fixture[key], dtype=np.float64)
        bounds.extend(sorted((float(values[int(low)]), float(values[int(high)]))))
    return tuple(bounds)


class _FakePage:
    def __init__(self, page_id, page_kind, params, source_id="src"):
        self.page_id = page_id
        self.page_kind = page_kind
        self.source_id = source_id
        self.provenance = {"params": copy.deepcopy(params)}


class _FakeWorkspace:
    def __init__(self, pages):
        self.pages = list(pages)
        self.calls = []
        self.fail_on = None

    def list_pages(self, source_id=None):
        return tuple(self.pages)

    def list_sources(self):
        return ()

    def list_views(self):
        return ()

    def update_page_params(self, page_id, params, *, recompute=True):
        self.calls.append((str(page_id), copy.deepcopy(dict(params)), bool(recompute)))
        if self.fail_on is not None and str(page_id) == str(self.fail_on):
            return SimpleNamespace(ok=False, code="invalid_params", message="模拟写入失败")
        for page in self.pages:
            if page.page_id == page_id:
                page.provenance["params"].update(copy.deepcopy(dict(params)))
        return SimpleNamespace(ok=True, code="ok", message="页面参数已更新。")


class _DirectCalibrationShell:
    """测试用最小外壳：把原位定标公开命令直接转发给 DataService。"""

    def __init__(self, data):
        self._data = data
        self.commands = []

    def execute_command(self, command_id, **kwargs):
        self.commands.append((str(command_id), dict(kwargs)))
        if str(command_id) != COMMAND_APPLY_CALIBRATION:
            return SimpleNamespace(ok=False, code="unknown_command", message="", result=None)
        result = self._data.apply_calibration(**kwargs)
        return SimpleNamespace(
            ok=bool(getattr(result, "ok", False)),
            code=str(getattr(result, "code", "")),
            message=str(getattr(result, "message", "")),
            result=result,
        )


class _FakeDoubleTransform:
    transform_id = "fake.builtin.double"

    def matches(self, source_id, data_generation):
        return True

    def transform(self, snapshot):
        import dataclasses

        return dataclasses.replace(snapshot, array=np.asarray(snapshot.array) * 2.0)


class CalibrationPhase4Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="bandscope-calib-phase4-")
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
        (settings / "builtin.data.json").write_text(
            json.dumps({"derived_root": str(self.tmp_root / "derived")}), encoding="utf-8"
        )
        runtime = KernelRuntime(data_root=data_root)
        receipt = runtime.boot()
        self.runtime = runtime
        self.assertTrue(receipt.ok, receipt.to_dict())
        self.assertIn("builtin.calibration", receipt.activated)
        workspace = runtime.services.lookup(CORE_WORKSPACE)
        data = runtime.services.lookup(CORE_DATA)
        canvas = runtime.services.lookup(CORE_CANVAS)
        shell = runtime.services.lookup(CORE_SHELL)
        self.instance = runtime.active_instance("builtin.calibration")
        self.plugin = self.instance.plugin
        self.cal_runtime = self.plugin.runtime
        return workspace, data, canvas, shell

    def controller(self):
        data_instance = self.runtime.active_instance("builtin.data")
        return data_instance.plugin.ui_controller

    def load_fixture(self, data, name="syn4d.npz", shape=(4, 3, 5, 4)):
        fixture = write_synthetic_4d(self.tmp_root / name, shape=shape)
        receipt = data.load_source(str(fixture["path"]), display_name="合成 4D")
        self.assertTrue(receipt.ok, receipt.message)
        return fixture, receipt.source_id

    # ------------------------------------------------------------------ G2-018 / G2-023 动量原位重映射
    def test_inplace_momentum_remaps_page_geometry_and_preserves_unaffected(self):
        workspace, data, _canvas, shell = self.boot()
        fixture, source_id = self.load_fixture(data)
        kx, ky, energy = fixture["kx"], fixture["ky"], fixture["E"]
        params = {
            "frame_index": 0,
            "axis_interval": {
                "axis_key": "X",
                "minimum": float(kx[0]),
                "maximum": float(kx[3]),
                "low": float(kx[1]),
                "up": float(kx[2]),
                "locked": True,
            },
            "axis_domain": {"minimum": float(kx[0]), "maximum": float(kx[2])},
            "crop_regions": [
                {
                    "view": "3d",
                    "axes": ["X", "Y", "E"],
                    "bounds": [
                        float(kx[0]), float(kx[2]),
                        float(ky[0]), float(ky[2]),
                        float(energy[0]), float(energy[3]),
                    ],
                },
                {
                    "view": "2d",
                    "axes": ["Y", "X"],
                    "bounds": [float(ky[0]), float(ky[2]), float(kx[0]), float(kx[3])],
                },
            ],
        }
        # Geometry remapping also covers stored legacy regions that do not
        # form a renderable crop chain (3-D followed by Y/X without collapse).
        page_receipt = workspace.create_page(
            "builtin:home", source_id=source_id, params=params, title="主页",
            open_view=False, activate=False,
        )
        self.assertTrue(page_receipt.ok, page_receipt.message)
        views_before = workspace.list_views()
        invalid_chain = workspace.open_page_in_new_view(page_receipt.page_id)
        self.assertFalse(invalid_chain.ok)
        self.assertEqual(invalid_chain.code, "surface_unavailable")
        self.assertEqual(workspace.list_views(), views_before)
        e_params = {
            "axis_interval": {
                "axis_key": "E",
                "minimum": float(energy[4]),
                "maximum": float(energy[0]),
                "low": float(energy[3]),
                "up": float(energy[1]),
                "locked": False,
            }
        }
        e_page = workspace.create_page(
            "builtin:home", source_id=source_id, params=e_params, title="E 切片",
            open_view=False, activate=False,
        )
        self.assertTrue(e_page.ok, e_page.message)
        sel_receipt = workspace.create_page(
            "builtin:home", source_id=source_id, params={"frame_index": 0},
            title="选区页", open_view=True, activate=True,
        )
        self.assertTrue(sel_receipt.ok, sel_receipt.message)
        sel_page_id = str(sel_receipt.page_id)
        sel_view_id = str(sel_receipt.view_id)
        selection = CropSelection(
            "3d", ("X", "Y", "E"), _selection_bounds(fixture, ((1, 3), (0, 2), (1, 3)))
        )
        draft = CropSelection(
            "3d", ("X", "Y", "E"), _selection_bounds(fixture, ((0, 2), (1, 2), (0, 4)))
        )
        added = shell.execute_command(
            "builtin.crop_selection:add_selection", view_id=sel_view_id
        )
        self.assertTrue(added.ok, added.message)
        self.assertTrue(added.result.get("ok"), added.result)
        selection_id = int(added.result["selection_id"])
        crop_manager = self.runtime.active_instance("builtin.crop_selection").plugin._manager
        self.assertTrue(
            crop_manager.selection_controller.update_selection(selection_id, selection)
        )
        crop_controller = crop_manager.crop_controller
        crop_controller.page_id = sel_page_id
        crop_controller.set_selection(draft)
        listed_before = shell.execute_command(
            "builtin.crop_selection:list_selections", view_id=sel_view_id
        )
        self.assertTrue(listed_before.ok, listed_before.message)
        before_entries = list(listed_before.result.get("entries") or ())
        self.assertEqual(len(before_entries), 1)
        np.testing.assert_allclose(
            before_entries[0]["selection"]["bounds"], selection.bounds, rtol=0, atol=1e-9
        )
        raw_before = np.array(fixture["data"], copy=True)
        source_ids_before = [record.source_id for record in workspace.list_sources()]
        pages_before = [page.page_id for page in workspace.list_pages(source_id)]

        point_a, point_b, target, zero_point = (0.0, 0.0), (1.0, 2.0), 3.5, (1.0, 1.0)
        outcome = self.cal_runtime.apply_momentum(
            point_a, point_b, target, "Å⁻¹", zero_point=zero_point, page_id=page_receipt.page_id
        )
        self.assertTrue(outcome.get("ok"), outcome)
        expected = calibrate_momentum_axes(
            kx, ky, point_a, point_b, target, unit="Å⁻¹", zero_point=zero_point
        )
        # 源与页面树不变，原始强度不变
        self.assertEqual([record.source_id for record in workspace.list_sources()], source_ids_before)
        self.assertEqual([page.page_id for page in workspace.list_pages(source_id)], pages_before)
        np.testing.assert_array_equal(
            data.capture_view_data(scope="source_raw", include_source_transforms=False).array,
            raw_before,
        )
        updated = workspace.get_page(page_receipt.page_id).provenance["params"]
        interval = updated["axis_interval"]
        self.assertEqual(interval["axis_key"], "X")
        self.assertAlmostEqual(interval["minimum"], expected.x[0], places=9)
        self.assertAlmostEqual(interval["maximum"], expected.x[3], places=9)
        self.assertAlmostEqual(interval["low"], expected.x[1], places=9)
        self.assertAlmostEqual(interval["up"], expected.x[2], places=9)
        self.assertTrue(interval["locked"])
        domain = updated["axis_domain"]
        self.assertAlmostEqual(domain["minimum"], expected.x[0], places=9)
        self.assertAlmostEqual(domain["maximum"], expected.x[2], places=9)
        regions = updated["crop_regions"]
        self.assertEqual(regions[0]["axes"], ["X", "Y", "E"])
        np.testing.assert_allclose(
            regions[0]["bounds"],
            [
                expected.x[0], expected.x[2],
                expected.y[0], expected.y[2],
                energy[0], energy[3],
            ],
            rtol=0, atol=1e-9,
        )
        np.testing.assert_allclose(
            regions[1]["bounds"],
            [expected.y[0], expected.y[2], expected.x[0], expected.x[3]],
            rtol=0, atol=1e-9,
        )
        # 真实框选条目经公开命令读回：按旧→逻辑→新物理重映射
        listed = shell.execute_command(
            "builtin.crop_selection:list_selections", view_id=sel_view_id
        )
        self.assertTrue(listed.ok, listed.message)
        entries = list(listed.result.get("entries") or ())
        self.assertEqual(len(entries), 1)
        expected_bounds = tuple(
            value
            for old_axis, new_axis, old_pair in (
                (kx, expected.x, (kx[1], kx[3])),
                (ky, expected.y, (ky[0], ky[2])),
                (energy, energy, (energy[1], energy[3])),
            )
            for value in sorted(
                (_mapped(old_axis, new_axis, old_pair[0]), _mapped(old_axis, new_axis, old_pair[1]))
            )
        )
        np.testing.assert_allclose(
            entries[0]["selection"]["bounds"], expected_bounds, rtol=0, atol=1e-9
        )
        self.assertFalse(np.allclose(entries[0]["selection"]["bounds"], selection.bounds))
        # 裁剪草稿同样重映射
        draft_after = crop_controller.selection_for_page(sel_page_id)
        self.assertIsNotNone(draft_after)
        expected_draft_bounds = tuple(
            value
            for old_axis, new_axis, old_pair in (
                (kx, expected.x, (kx[0], kx[2])),
                (ky, expected.y, (ky[1], ky[2])),
                (energy, energy, (energy[0], energy[4])),
            )
            for value in sorted(
                (_mapped(old_axis, new_axis, old_pair[0]), _mapped(old_axis, new_axis, old_pair[1]))
            )
        )
        np.testing.assert_allclose(
            draft_after.bounds, expected_draft_bounds, rtol=0, atol=1e-9
        )
        # 定标后从该页创建 EDC：掩膜必须使用已重映射的选区边界
        spec_plugin = self.runtime.active_instance("builtin.spectral_analysis").plugin
        edc_receipt = spec_plugin.runtime.create_edc(
            sel_page_id, open_view=False, activate=False
        )
        self.assertTrue(edc_receipt.ok, edc_receipt.message)
        edc_page = workspace.get_page(edc_receipt.page_id)
        provider = spec_plugin.provider("builtin:edc_curve")
        edc_snapshot = provider.compute_render_model(edc_page, data, _Cancel())
        frame = np.asarray(fixture["data"][..., 0])
        expected_intensity = frame[1:4, 0:3, 1:4].sum(axis=(0, 1), dtype=np.float64)
        np.testing.assert_allclose(edc_snapshot.axes[0].values, energy[1:4], atol=1e-9)
        np.testing.assert_allclose(edc_snapshot.array, expected_intensity, atol=1e-4)
        # 未受影响轴页面（E）保持不变
        e_updated = workspace.get_page(e_page.page_id).provenance["params"]["axis_interval"]
        self.assertAlmostEqual(e_updated["minimum"], float(energy[4]), places=9)
        self.assertAlmostEqual(e_updated["maximum"], float(energy[0]), places=9)
        self.assertAlmostEqual(e_updated["low"], float(energy[3]), places=9)
        self.assertAlmostEqual(e_updated["up"], float(energy[1]), places=9)
        # 恢复自动分配清回定标前坐标
        self.assertTrue(data.reset_axes(source_id).ok)
        axes = {axis.role: axis for axis in data.list_axes(source_id)}
        np.testing.assert_allclose(axes["X"].values, kx)
        np.testing.assert_allclose(axes["Y"].values, ky)
        self.assertEqual(len(list(data.list_sources())), 1)

    # ------------------------------------------------------------------ G2-018 能量定标反向与排序
    def test_inplace_energy_reversed_remaps_only_e_geometry(self):
        workspace, data, _canvas, _shell = self.boot()
        fixture, source_id = self.load_fixture(data)
        kx, ky, energy = fixture["kx"], fixture["ky"], fixture["E"]
        params = {
            "slice_info": {"axis": 2, "index": 2},
            "axis_interval": {
                "axis_key": "E",
                "minimum": float(energy[4]),
                "maximum": float(energy[0]),
                "low": float(energy[0]),
                "up": float(energy[3]),
                "locked": False,
            },
            "axis_domain": {"minimum": float(energy[4]), "maximum": float(energy[0])},
            "crop_regions": [
                {
                    "view": "3d",
                    "axes": ["X", "Y", "E"],
                    "bounds": [
                        float(kx[0]), float(kx[2]),
                        float(ky[0]), float(ky[2]),
                        float(energy[4]), float(energy[1]),
                    ],
                }
            ],
        }
        page_receipt = workspace.create_page(
            "builtin:home", source_id=source_id, params=params, title="主页",
            open_view=False, activate=True,
        )
        self.assertTrue(page_receipt.ok, page_receipt.message)
        reference, second, spacing = 4.0, 1.0, 0.5
        outcome = self.cal_runtime.apply_energy(
            reference, second, spacing, "eV", page_id=page_receipt.page_id
        )
        self.assertTrue(outcome.get("ok"), outcome)
        expected = calibrate_energy_axis(energy, reference, second, spacing, unit="eV")
        updated = workspace.get_page(page_receipt.page_id).provenance["params"]
        interval = updated["axis_interval"]
        mapped_min = _mapped(energy, expected.energy, energy[4])
        mapped_max = _mapped(energy, expected.energy, energy[0])
        self.assertAlmostEqual(interval["minimum"], min(mapped_min, mapped_max), places=9)
        self.assertAlmostEqual(interval["maximum"], max(mapped_min, mapped_max), places=9)
        low = _mapped(energy, expected.energy, energy[0])
        up = _mapped(energy, expected.energy, energy[3])
        self.assertAlmostEqual(interval["low"], min(low, up), places=9)
        self.assertAlmostEqual(interval["up"], max(low, up), places=9)
        domain = updated["axis_domain"]
        self.assertAlmostEqual(domain["minimum"], min(mapped_min, mapped_max), places=9)
        self.assertAlmostEqual(domain["maximum"], max(mapped_min, mapped_max), places=9)
        bounds = updated["crop_regions"][0]["bounds"]
        np.testing.assert_allclose(bounds[:4], params["crop_regions"][0]["bounds"][:4], atol=0)
        e_low = _mapped(energy, expected.energy, energy[4])
        e_up = _mapped(energy, expected.energy, energy[1])
        np.testing.assert_allclose(bounds[4:], [min(e_low, e_up), max(e_low, e_up)], atol=1e-9)
        # 仅能量零点：基于当前能量快照再次原位重映射
        zero_outcome = self.cal_runtime.apply_energy_zero(
            2.0, snapshot=self.cal_runtime.last_snapshot, page_id=page_receipt.page_id
        )
        self.assertTrue(zero_outcome.get("ok"), zero_outcome)
        expected_zero = set_energy_zero(expected.energy, 2.0)
        updated_zero = workspace.get_page(page_receipt.page_id).provenance["params"]
        z_low = _mapped(expected.energy, expected_zero, expected.energy[0])
        z_up = _mapped(expected.energy, expected_zero, expected.energy[3])
        zp = updated_zero["axis_interval"]
        self.assertAlmostEqual(zp["low"], min(z_low, z_up), places=9)
        self.assertAlmostEqual(zp["up"], max(z_low, z_up), places=9)
        self.assertEqual(len(list(data.list_sources())), 1)

    # ------------------------------------------------------------------ G2-018 失败回滚
    def test_inplace_calibration_rolls_back_pages_and_core_on_failure(self):
        fixture = write_synthetic_4d(self.tmp_root / "rollback.npz", shape=(4, 3, 5, 4))
        kx, ky = fixture["kx"], fixture["ky"]
        params = {
            "axis_interval": {
                "axis_key": "X",
                "minimum": float(kx[0]),
                "maximum": float(kx[3]),
                "low": float(kx[1]),
                "up": float(kx[2]),
            }
        }
        pages = [_FakePage("page-1", "builtin:home", params), _FakePage("page-2", "builtin:home", params)]
        workspace = _FakeWorkspace(pages)
        data = DataService(derived_root=self.tmp_root / "derived", workspace_provider=lambda: workspace)
        try:
            loaded = data.load_source(str(fixture["path"]), display_name="回滚")
            self.assertTrue(loaded.ok, loaded.message)
            source_id = loaded.source_id
            generation_before = data.list_sources()[0].data_generation
            axes_before = {axis.role: np.array(axis.values, copy=True) for axis in data.list_axes(source_id)}
            expected = calibrate_momentum_axes(kx, ky, (0.0, 0.0), (1.0, 2.0), 2.0, unit="Å⁻¹")
            workspace.fail_on = "page-2"
            receipt = data.apply_calibration(
                source_id,
                kind="momentum",
                x=expected.x.tolist(),
                y=expected.y.tolist(),
                units={"X": "Å⁻¹", "Y": "Å⁻¹"},
            )
            self.assertFalse(receipt.ok)
            self.assertIn("页面参数", receipt.message)
            # 第二页失败后，第一页已回滚为原参数
            self.assertEqual(workspace.calls[0][0], "page-1")
            self.assertEqual(workspace.calls[-1][0], "page-1")
            self.assertIn("axis_interval", workspace.calls[-1][1])
            self.assertAlmostEqual(
                workspace.calls[-1][1]["axis_interval"]["minimum"], float(kx[0]), places=9
            )
            self.assertAlmostEqual(
                pages[0].provenance["params"]["axis_interval"]["maximum"], float(kx[3]), places=9
            )
            axes_after = {axis.role: axis.values for axis in data.list_axes(source_id)}
            np.testing.assert_allclose(axes_after["X"], axes_before["X"])
            np.testing.assert_allclose(axes_after["Y"], axes_before["Y"])
            self.assertEqual(data.list_sources()[0].data_generation, generation_before)
            self.assertTrue(data.is_generation_current(generation_before))
        finally:
            data.close()

    # ------------------------------------------------------------------ G2-019 未变换原始强度
    def test_calibration_uses_untransformed_raw_intensity(self):
        fixture = write_synthetic_4d(self.tmp_root / "rawcheck.npz", shape=(4, 3, 5, 4))
        data = DataService(
            derived_root=self.tmp_root / "derived",
            transforms_provider=lambda: [_FakeDoubleTransform()],
        )
        try:
            loaded = data.load_source(str(fixture["path"]), display_name="去噪源")
            self.assertTrue(loaded.ok, loaded.message)
            source_id = loaded.source_id
            # 普通显示/原始抓取会应用源级变换（×2），定标必须绕过它
            transformed = data.capture_view_data(scope="source_raw")
            np.testing.assert_allclose(transformed.array, fixture["data"] * 2.0)
            shell = _DirectCalibrationShell(data)
            runtime = CalibrationRuntime(
                SimpleNamespace(logger=None, get_service=lambda *_a, **_k: None),
                data=data,
                shell=shell,
            )
            raw_snapshot = runtime._source_snapshot()
            np.testing.assert_array_equal(raw_snapshot.array, fixture["data"])
            self.assertEqual(raw_snapshot.metadata.get("source_transforms_applied"), [])
            self.assertNotIn("applied_transforms", raw_snapshot.metadata)
            outcome = runtime.apply_momentum(
                (0.0, 0.0), (1.0, 2.0), 3.5, "Å⁻¹", zero_point=(1.0, 1.0)
            )
            self.assertTrue(outcome.get("ok"), outcome)
            self.assertEqual(outcome.get("mode"), "in_place")
            # 原位定标后原始强度保持未变换体
            raw_after = data.capture_view_data(
                scope="source_raw", include_source_transforms=False
            )
            np.testing.assert_array_equal(raw_after.array, fixture["data"])
            export_path = self.tmp_root / "raw_export.npz"
            exported = runtime.export_calibrated(str(export_path))
            self.assertTrue(exported.get("ok"), exported)
            with np.load(str(export_path)) as payload:
                np.testing.assert_array_equal(payload["sample"], fixture["data"])
            # 显式派生新源同样使用未变换强度
            derived = runtime.apply_momentum(
                (0.0, 0.0), (1.0, 2.0), 2.0, "Å⁻¹", as_new_source=True
            )
            self.assertTrue(derived.get("ok"), derived)
            self.assertEqual(derived.get("mode"), "derived")
            np.testing.assert_array_equal(
                runtime.last_snapshot.array, fixture["data"]
            )
            derived_file = Path(str(derived.get("file_path") or ""))
            if derived_file.is_file():
                with np.load(str(derived_file)) as payload:
                    np.testing.assert_array_equal(payload["sample"], fixture["data"])
        finally:
            data.close()

    def test_inplace_without_shell_uses_contract_command_only(self):
        fixture = write_synthetic_4d(self.tmp_root / "noshell.npz", shape=(4, 3, 5, 4))
        data = DataService(derived_root=self.tmp_root / "derived_noshell")
        try:
            loaded = data.load_source(str(fixture["path"]), display_name="无外壳源")
            self.assertTrue(loaded.ok, loaded.message)
            ctx = SimpleNamespace(
                logger=None,
                get_service=lambda *_args, **_kwargs: None,
            )
            runtime = CalibrationRuntime(ctx, data=data)
            outcome = runtime.apply_momentum(
                (0.0, 0.0), (1.0, 2.0), 3.0, "Å⁻¹", zero_point=(1.0, 1.0)
            )
            # 不得回退调用非契约的 data.apply_calibration；仅公开命令路径可用。
            self.assertFalse(outcome.get("ok"), outcome)
            self.assertEqual(outcome.get("code"), "command_unavailable")
        finally:
            data.close()

    # ------------------------------------------------------------------ G2-020 / G2-021 上下文、单实例与失败通知
    def test_dialog_context_single_instance_parent_and_failure_notice(self):
        workspace, data, _canvas, shell = self.boot()
        fixture, source_id = self.load_fixture(data)
        home = workspace.create_page(
            "builtin:home",
            source_id=source_id,
            params={"frame_index": 1, "slice_axis": 2, "slice_index": 1},
            title="主页",
            open_view=False,
            activate=True,
        )
        self.assertTrue(home.ok, home.message)
        window = shell._ensure_window_raw()
        self.assertIsNotNone(window)
        momentum = self.cal_runtime.open_momentum_dialog(source_id=source_id)
        self.assertIsNotNone(momentum)
        self.assertEqual(momentum.energy_index, 1)
        self.assertEqual(momentum.scan_index, 1)
        # 单实例：再次触发聚焦同一实例
        again = self.cal_runtime.open_momentum_dialog(source_id=source_id)
        self.assertIs(again, momentum)
        self.assertEqual(
            len([d for d in self.cal_runtime._dialogs if type(d) is type(momentum)]), 1
        )
        energy = self.cal_runtime.open_energy_dialog(source_id=source_id)
        self.assertIsNotNone(energy)
        self.assertEqual(energy.plane, "XZ")
        self.assertEqual(energy.normal_index, 0)
        self.assertEqual(energy.scan_index, 1)
        self.assertIsNot(energy, momentum)
        # 父窗口为主窗口
        self.assertIs(momentum.parent(), window)
        self.assertIs(energy.parent(), window)
        self.assertFalse(momentum.isModal())
        self.assertFalse(energy.isModal())
        # 取消/关闭不改变工作区
        sources_before = list(workspace.list_sources())
        pages_before = [page.page_id for page in workspace.list_pages()]
        axes_before = {
            axis.role: np.array(axis.values, copy=True) for axis in data.list_axes(source_id)
        }
        momentum.reject()
        energy.reject()
        process_events(self.app)
        self.assertEqual(list(workspace.list_sources()), sources_before)
        self.assertEqual([page.page_id for page in workspace.list_pages()], pages_before)
        for axis in data.list_axes(source_id):
            np.testing.assert_array_equal(axis.values, axes_before[axis.role])
        self.assertNotIn("momentum", self.cal_runtime._active_dialogs)
        self.assertNotIn("energy", self.cal_runtime._active_dialogs)

    def test_dialog_failure_notifies_without_source(self):
        workspace, _data, _canvas, shell = self.boot()
        dialog = self.cal_runtime.open_momentum_dialog()
        self.assertIsNone(dialog)
        self.assertTrue(self.cal_runtime.notices)
        self.assertEqual(self.cal_runtime.notices[-1][0], "error")
        self.assertIn("定标", self.cal_runtime.notices[-1][1])
        self.assertTrue(self.cal_runtime.last_error)
        receipt = shell.execute_command("builtin.calibration:open_momentum_dialog")
        self.assertTrue(receipt.ok, receipt.message)
        self.assertIsNone(receipt.result)
        self.assertEqual(list(workspace.list_sources()), [])

    # ------------------------------------------------------------------ 轴对话框不再承载旧定标入口
    def test_axis_dialog_buttons_open_calibration_dialog_and_cancel_is_harmless(self):
        workspace, data, _canvas, shell = self.boot()
        fixture, source_id = self.load_fixture(data)
        home = workspace.create_page(
            "builtin:home", source_id=source_id, params={"frame_index": 0},
            title="主页", open_view=False, activate=True,
        )
        self.assertTrue(home.ok, home.message)
        controller = self.controller()
        dialog = controller.build_axis_dialog(source_id)
        self.assertIsNotNone(dialog)
        try:
            sources_before = list(workspace.list_sources())
            pages_before = [page.page_id for page in workspace.list_pages()]
            axes_before = {
                axis.role: np.array(axis.values, copy=True) for axis in data.list_axes(source_id)
            }
            self.assertFalse(hasattr(dialog, "calibration_button"))
            self.assertFalse(hasattr(dialog, "energy_calibration_button"))
            # 公开定标命令仍可按需打开并安全取消，不改变工作区。
            receipt_m = shell.execute_command("builtin.calibration:open_momentum_dialog", source_id=source_id)
            self.assertTrue(receipt_m.ok, receipt_m)
            process_events(self.app)
            momentums = [
                item for item in self.cal_runtime._dialogs
                if type(item).__name__ == "MomentumCalibrationDialog"
            ]
            self.assertEqual(len(momentums), 1)
            momentums[0].reject()
            process_events(self.app)
            receipt_e = shell.execute_command("builtin.calibration:open_energy_dialog", source_id=source_id)
            self.assertTrue(receipt_e.ok, receipt_e)
            process_events(self.app)
            energies = [
                item for item in self.cal_runtime._dialogs
                if type(item).__name__ == "EnergyCalibrationDialog"
            ]
            self.assertEqual(len(energies), 1)
            self.assertEqual(energies[0].plane, "XZ")
            energies[0].reject()
            process_events(self.app)
            self.assertEqual(list(workspace.list_sources()), sources_before)
            self.assertEqual([page.page_id for page in workspace.list_pages()], pages_before)
            for axis in data.list_axes(source_id):
                np.testing.assert_array_equal(axis.values, axes_before[axis.role])
        finally:
            dialog.deleteLater()
            process_events(self.app)


if __name__ == "__main__":
    unittest.main()
