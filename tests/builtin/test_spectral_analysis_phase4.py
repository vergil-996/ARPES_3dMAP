# -*- coding: utf-8 -*-
"""阶段 4 能谱分析恢复回归：G5-009/010/011/014/017/020（离屏 + 合成数据）。"""
from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("MPLBACKEND", "Agg")

import numpy as np

from PyQt5.QtCore import QCoreApplication, QEvent
from PyQt5.QtWidgets import QApplication

from bandscope.builtin.spectral_analysis import contexts
from bandscope.contracts.data import DataKind
from bandscope.contracts.errors import ErrorCode
from bandscope.contracts.services import (
    CORE_CANVAS,
    CORE_DATA,
    CORE_SHELL,
    CORE_WORKSPACE,
    EXT_UI_SLOTS,
)
from bandscope.contracts.ui import WorkspaceContext
from bandscope.core.crop_model import CropSelection
from bandscope.kernel.lifecycle import KernelRuntime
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


class _Cancel:
    cancelled = False

    def cancel(self):
        return None

    def raise_if_cancelled(self):
        return None


def write_curvature_4d(path: Path, *, shape=(5, 6, 7, 2)) -> dict:
    """-d2I/dq2 = 2 的已知曲率 4D；坐标间距不是 1，可检出误用索引求导。"""
    nx, ny, ne, nt = (int(v) for v in shape)
    kx = np.linspace(-1.0, 1.0, nx, dtype=np.float64)
    ky = np.linspace(-2.0, 2.0, ny, dtype=np.float64)
    energy = np.linspace(-1.5, 1.5, ne, dtype=np.float64)
    frame = -(
        kx[:, None, None] ** 2 + ky[None, :, None] ** 2 + energy[None, None, :] ** 2
    )
    data = np.stack([frame * (1.0 + i) for i in range(nt)], axis=3)
    scan = np.linspace(0.0, 60.0, nt, dtype=np.float64)
    np.savez(
        str(path),
        sample=data,
        kx=kx,
        ky=ky,
        E=energy,
        time=scan,
        axis_order=np.asarray(["X", "Y", "E", "T"]),
        scan_type=np.asarray(["time"]),
        scan_name=np.asarray(["Delay"]),
        kx_unit=np.asarray(["Å⁻¹"]),
        ky_unit=np.asarray(["Å⁻¹"]),
        E_unit=np.asarray(["eV"]),
        time_unit=np.asarray(["fs"]),
    )
    return {"path": path, "data": data, "kx": kx, "ky": ky, "E": energy, "scan": scan}


def write_axis_curvature_4d(path: Path, axis: str, *, shape=(4, 3, 5, 2)) -> dict:
    bounds = {
        "X": np.linspace(-1.0, 1.0, shape[0]),
        "Y": np.linspace(-2.0, 2.0, shape[1]),
        "E": np.linspace(-1.5, 1.5, shape[2]),
    }
    value = bounds[axis]
    reshape = [1, 1, 1]
    reshape[["X", "Y", "E"].index(axis)] = value.size
    frame = np.broadcast_to(-(value.reshape(reshape) ** 2), shape[:3]).astype(np.float64)
    data = np.stack([frame, frame * 2.0], axis=3)
    np.savez(
        str(path),
        sample=data,
        kx=bounds["X"],
        ky=bounds["Y"],
        E=bounds["E"],
        time=np.asarray([0.0, 10.0]),
        axis_order=np.asarray(["X", "Y", "E", "T"]),
        scan_type=np.asarray(["time"]),
        scan_name=np.asarray(["Delay"]),
        kx_unit=np.asarray(["Å⁻¹"]),
        ky_unit=np.asarray(["Å⁻¹"]),
        E_unit=np.asarray(["eV"]),
        time_unit=np.asarray(["fs"]),
    )
    return {"path": path, "data": data, **bounds}


def box2d_from_indices(coords: dict, axes, ranges) -> CropSelection:
    bounds = []
    for key, indices in zip(axes, ranges):
        values = np.asarray(coords[key], dtype=np.float64)
        bounds.extend(sorted((float(values[int(indices[0])]), float(values[int(indices[1])]))))
    return CropSelection("2d", tuple(axes), tuple(bounds))


class SpectralPhase4Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="bandscope-spectral-p4-")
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
        instance = runtime.active_instance("builtin.spectral_analysis")
        self.assertIsNotNone(instance)
        self.plugin = instance.plugin
        self.ctx = instance.context
        self.workspace = runtime.services.lookup(CORE_WORKSPACE)
        self.data = runtime.services.lookup(CORE_DATA)
        self.shell = runtime.services.lookup(CORE_SHELL)
        self.canvas = runtime.services.lookup(CORE_CANVAS)
        return self.workspace, self.data, self.shell

    def load(self, fixture: dict, *, name="合成 4D"):
        receipt = self.data.load_source(str(fixture["path"]), display_name=name)
        self.assertTrue(receipt.ok, receipt.message)
        return receipt.source_id

    def make_home(self, source_id, **params):
        receipt = self.workspace.create_page(
            "builtin:home",
            source_id=source_id,
            params=dict(params or {"frame_index": 0}),
            title="主页",
            open_view=False,
            activate=False,
        )
        self.assertTrue(receipt.ok, receipt.message)
        return self.workspace.get_page(receipt.page_id)

    def set_selections(self, view_id, selections):
        entries = []
        for selection in selections:
            added = self.shell.execute_command(
                "builtin.crop_selection:add_selection", view_id=view_id
            )
            self.assertTrue(added.ok, added.message)
            selection_id = int(added.result["selection_id"])
            controller = self.runtime.active_instance(
                "builtin.crop_selection"
            ).plugin._manager.selection_controller
            self.assertTrue(controller.update_selection(selection_id, selection))
        listed = self.shell.execute_command(
            "builtin.crop_selection:list_selections", view_id=view_id
        )
        self.assertTrue(listed.ok, listed.message)
        return list(listed.result.get("entries") or ())

    def make_axis_page(self, fixture, *, axis_index=2, source_id=None):
        home = self.make_home(source_id or self.load(fixture))
        sliced = self.shell.execute_command(
            "builtin.slicing:slice_three_directions", source_page_id=home.page_id
        )
        self.assertTrue(sliced.ok, sliced.message)
        target = None
        for item in tuple(sliced.result or ()):
            candidate = self.workspace.get_page(item.page_id)
            if int(candidate.provenance["params"].get("axis_index", -1)) == axis_index:
                target = candidate
                break
        self.assertIsNotNone(target)
        views = [
            view
            for view in self.workspace.list_views()
            if str(getattr(view, "page_id", "")) == target.page_id
        ]
        self.assertTrue(views)
        return home, target, str(views[0].view_id)

    # ------------------------------------------------------------------ G5-009
    def test_g5_009_requires_two_scan_frames(self):
        snapshot_single = SimpleNamespace(
            array=np.ones((2, 3, 4, 1), dtype=np.float32), axes=(), scan=None
        )
        with self.assertRaises(ValueError) as single_error:
            contexts.compute_slice_dos_curve(snapshot_single, {"view": "3d"}, {})
        self.assertIn("两个扫描帧", str(single_error.exception))
        snapshot_static = SimpleNamespace(
            array=np.ones((2, 3, 4), dtype=np.float32), axes=(), scan=None
        )
        with self.assertRaises(ValueError) as static_error:
            contexts.compute_slice_dos_curve(snapshot_static, {"view": "3d"}, {})
        self.assertIn("扫描轴", str(static_error.exception))
        # 两帧手工校验：每帧 2*3*4=24 体素，强度 1 与 3 分别求和 24 / 72
        array = np.empty((2, 3, 4, 2), dtype=np.float32)
        array[..., 0] = 1.0
        array[..., 1] = 3.0
        snapshot_ok = SimpleNamespace(array=array, axes=(), scan=None)
        scan, intensity, xlabel, ylabel = contexts.compute_slice_dos_curve(
            snapshot_ok, {"view": "3d"}, {}
        )
        np.testing.assert_array_equal(scan, np.array([0.0, 1.0]))
        np.testing.assert_allclose(intensity, np.array([24.0, 72.0]), atol=1e-6)
        self.assertEqual(xlabel, "Delay")
        self.assertEqual(ylabel, "Intensity (a.u.)")
        # 运行时：shape=(...,1) 4D 拒绝且不建页
        workspace, _data, _shell = self.boot()
        fixture = write_synthetic_4d(self.tmp_root / "oneframe.npz", shape=(4, 3, 5, 1))
        source_id = self.load(fixture, name="单帧")
        home = self.make_home(source_id)
        pages_before = len(workspace.list_pages())
        receipt = self.plugin.runtime.create_slice_dos(
            home.page_id, open_view=False, activate=False
        )
        self.assertFalse(receipt.ok)
        self.assertEqual(receipt.code, ErrorCode.INPUT_UNAVAILABLE.value)
        self.assertIn("扫描", receipt.message)
        self.assertEqual(len(workspace.list_pages()), pages_before)

    # ------------------------------------------------------------------ G5-010
    def test_g5_010_2d_no_whole_image_fallback_and_activation(self):
        workspace, _data, _shell = self.boot()
        fixture = write_synthetic_4d(self.tmp_root / "s4d.npz")
        coords = {"X": fixture["kx"], "Y": fixture["ky"], "E": fixture["E"], "delay": fixture["scan"]}
        home, target, view_id = self.make_axis_page(fixture, axis_index=2)
        params = target.provenance["params"]
        self.assertFalse(params.get("crop_regions"))  # 无 crop_regions 路径也不得 UnboundLocalError
        pages_before = len(workspace.list_pages())
        # 1) 无选区拒绝
        receipt = self.plugin.runtime.create_slice_dos(
            target.page_id, open_view=False, activate=False
        )
        self.assertFalse(receipt.ok)
        self.assertIn("有效框选范围", receipt.message)
        self.assertEqual(len(workspace.list_pages()), pages_before)
        # 2) 错误 axes 拒绝
        self.set_selections(
            view_id, [box2d_from_indices(coords, ("Y", "E"), ((0, 1), (0, 2)))]
        )
        wrong = self.plugin.runtime.create_slice_dos(
            target.page_id, open_view=False, activate=False
        )
        self.assertFalse(wrong.ok)
        self.assertIn("有效框选范围", wrong.message)
        self.assertEqual(len(workspace.list_pages()), pages_before)
        # 3) 正确 axes 且激活 -> 按 2D 选区与法向区间积分
        selection = box2d_from_indices(coords, ("X", "Y"), ((0, 1), (0, 2)))
        self.set_selections(view_id, [selection])
        good = self.plugin.runtime.create_slice_dos(
            target.page_id, open_view=False, activate=False
        )
        self.assertTrue(good.ok, good.message)
        page = workspace.get_page(good.page_id)
        provider = self.plugin.provider("builtin:slice_dos")
        snapshot = provider.compute_render_model(page, _data, _Cancel())
        low, up = sorted((int(params.get("low", 0)), int(params.get("up", params.get("low", 0)))))
        raw = fixture["data"][:, :, low : up + 1, :].sum(axis=2, dtype=np.float32)
        expected = np.array(
            [raw[0:2, 0:3, t].sum(dtype=np.float64) for t in range(raw.shape[2])]
        )
        np.testing.assert_allclose(snapshot.array, expected, atol=1e-4)
        self.assertEqual(tuple(snapshot.axes[0].values), tuple(fixture["scan"]))
        # 4) 非激活/被新错误选区取代后再次拒绝
        pages_before = len(workspace.list_pages())
        self.set_selections(
            view_id, [box2d_from_indices(coords, ("X", "E"), ((0, 1), (0, 2)))]
        )
        inactive = self.plugin.runtime.create_slice_dos(
            target.page_id, open_view=False, activate=False
        )
        self.assertFalse(inactive.ok)
        self.assertEqual(len(workspace.list_pages()), pages_before)
        # 4b) axes 正确但与数据完全不相交的激活选区同样拒绝
        pages_before = len(workspace.list_pages())
        self.set_selections(
            view_id,
            [CropSelection("2d", ("X", "Y"), (100.0, 200.0, 100.0, 200.0))],
        )
        disjoint = self.plugin.runtime.create_slice_dos(
            target.page_id, open_view=False, activate=False
        )
        self.assertFalse(disjoint.ok)
        self.assertIn("有效框选范围", disjoint.message)
        self.assertEqual(len(workspace.list_pages()), pages_before)
        # 5) 来源页带 crop_regions：裁剪后的有效交集参与积分
        crop = box2d_from_indices(coords, ("X", "Y"), ((0, 1), (0, 1)))
        updated = workspace.update_page_params(
            target.page_id, {"crop_regions": [crop.to_dict()]}
        )
        self.assertTrue(updated.ok, updated.message)
        self.set_selections(
            view_id, [box2d_from_indices(coords, ("X", "Y"), ((1, 2), (0, 2)))]
        )
        cropped_receipt = self.plugin.runtime.create_slice_dos(
            target.page_id, open_view=False, activate=False
        )
        self.assertTrue(cropped_receipt.ok, cropped_receipt.message)
        cropped_page = workspace.get_page(cropped_receipt.page_id)
        cropped_source = cropped_page.provenance["params"]["slice_source"]
        self.assertEqual(len(cropped_source["crop_regions"]), 1)
        self.assertEqual(tuple(cropped_source["crop_regions"][0]["axes"]), ("X", "Y"))
        cropped_snapshot = provider.compute_render_model(cropped_page, _data, _Cancel())
        # crop=X[0..1]∩Y[0..1]，selection=X[1..2]∩Y[0..2] -> 交集 X=1, Y=0..1
        expected_cropped = np.array(
            [
                fixture["data"][1:2, 0:2, low : up + 1, t].sum(dtype=np.float64)
                for t in range(fixture["data"].shape[3])
            ]
        )
        np.testing.assert_allclose(cropped_snapshot.array, expected_cropped, atol=1e-4)

    # ------------------------------------------------------------------ G5-011
    def test_g5_011_slice_dos_freezes_source_and_recomputes(self):
        workspace, data, _shell = self.boot()
        fixture = write_synthetic_4d(self.tmp_root / "freeze.npz")
        coords = {"X": fixture["kx"], "Y": fixture["ky"], "E": fixture["E"], "delay": fixture["scan"]}
        home, target, view_id = self.make_axis_page(fixture, axis_index=2)
        source_params = dict(target.provenance["params"])
        selection = box2d_from_indices(coords, ("X", "Y"), ((0, 1), (0, 2)))
        self.set_selections(view_id, [selection])
        receipt = self.plugin.runtime.create_slice_dos(
            target.page_id, open_view=False, activate=False
        )
        self.assertTrue(receipt.ok, receipt.message)
        page = workspace.get_page(receipt.page_id)
        params = page.provenance["params"]
        slice_source = params.get("slice_source")
        self.assertIsInstance(slice_source, dict)
        self.assertEqual(slice_source["source_page_id"], target.page_id)
        self.assertEqual(len(slice_source["selections"]), 1)
        frozen_selection = slice_source["selections"][0]["selection"]
        self.assertEqual(tuple(frozen_selection["axes"]), ("X", "Y"))
        self.assertEqual(tuple(frozen_selection["bounds"]), tuple(selection.bounds))
        low, up = sorted((int(source_params["low"]), int(source_params["up"])))
        normal = slice_source["normal_range"]
        self.assertEqual(normal["axis_index"], 2)
        self.assertEqual((int(normal["low"]), int(normal["up"])), (low, up))
        self.assertEqual(int(normal["mid"]), int(source_params["mid"]))
        self.assertEqual(slice_source["crop_regions"], [])
        self.assertEqual(slice_source["scan"]["frame_count"], 4)
        np.testing.assert_allclose(slice_source["scan"]["values"], fixture["scan"])
        self.assertEqual(slice_source["display_template"]["view"], "2d")
        self.assertEqual(slice_source["display_template"]["plot_axes"]["x_key"], "X")
        self.assertEqual(slice_source["display_template"]["plot_axes"]["y_key"], "Y")
        provider = self.plugin.provider("builtin:slice_dos")
        raw = fixture["data"][:, :, low : up + 1, :].sum(axis=2, dtype=np.float32)
        expected = np.array(
            [raw[0:2, 0:3, t].sum(dtype=np.float64) for t in range(raw.shape[2])]
        )
        first = provider.compute_render_model(page, data, _Cancel())
        max_dev = float(np.max(np.abs(np.asarray(first.array) - expected)))
        self.assertLess(max_dev, 1e-4)
        # 创建后修改来源选区与法向区间：结果页保持冻结几何
        controller = self.runtime.active_instance(
            "builtin.crop_selection"
        ).plugin._manager.selection_controller
        listed = self.shell.execute_command(
            "builtin.crop_selection:list_selections", view_id=view_id
        )
        active_id = listed.result.get("active_id")
        self.assertIsNotNone(active_id)
        controller.update_selection(
            int(active_id),
            CropSelection("2d", ("X", "Y"), (999.0, 1000.0, 999.0, 1000.0)),
        )
        workspace.update_page_params(
            target.page_id, {"low": 0, "up": 0, "mid": 0, "crop_regions": []}
        )
        second = provider.compute_render_model(page, data, _Cancel())
        frozen_dev = float(np.max(np.abs(np.asarray(second.array) - first.array)))
        self.assertLess(frozen_dev, 1e-12)
        # 去掉 measured_scan 后仍按冻结 slice_source 重算
        stripped = {
            key: value for key, value in params.items() if key != "measured_scan"
        }
        fake_page = SimpleNamespace(
            page_kind="builtin:slice_dos",
            page_id=page.page_id,
            title=page.title,
            provenance={"params": stripped},
        )
        recomputed = provider.compute_render_model(fake_page, data, _Cancel())
        recompute_dev = float(np.max(np.abs(np.asarray(recomputed.array) - expected)))
        self.assertLess(recompute_dev, 1e-4)
        # 导出与冻结曲线一致
        exported = provider.export_payload(page, "npz", data)
        with np.load(io.BytesIO(exported.data)) as archive:
            np.testing.assert_allclose(archive["intensity"], expected, atol=1e-4)
        # 3D 主页冻结扫描轴与空选区元数据
        home_dos = self.plugin.runtime.create_slice_dos(
            home.page_id, open_view=False, activate=False
        )
        self.assertTrue(home_dos.ok, home_dos.message)
        home_page = workspace.get_page(home_dos.page_id)
        home_source = home_page.provenance["params"]["slice_source"]
        self.assertEqual(home_source["display_template"]["view"], "3d")
        self.assertEqual(home_source["scan"]["frame_count"], 4)
        self.assertEqual(home_source["selections"], [])
        self.assertIsNone(home_source["normal_range"]["axis_index"])
        home_snapshot = provider.compute_render_model(home_page, data, _Cancel())
        measured_y = np.asarray(
            home_page.provenance["params"]["measured_scan"]["y"], dtype=np.float64
        )
        np.testing.assert_allclose(home_snapshot.array, measured_y, atol=1e-3)

    # ------------------------------------------------------------------ G5-014
    def test_g5_014_3d_second_derivative_directions_cancel_and_threshold(self):
        workspace, data, _shell = self.boot()
        fixture = write_curvature_4d(self.tmp_root / "curv.npz")
        source_id = self.load(fixture, name="已知曲率 4D")
        home = self.make_home(source_id)
        pages_before = len(workspace.list_pages())
        with patch.object(
            self.plugin.runtime, "_ask_derivative_axis", return_value=None
        ) as ask:
            cancelled = self.plugin.runtime.create_second_derivative(
                home.page_id, open_view=False, activate=False
            )
        self.assertTrue(ask.called)
        self.assertFalse(cancelled.ok)
        self.assertEqual(cancelled.code, ErrorCode.CANCELLED.value)
        self.assertEqual(len(workspace.list_pages()), pages_before)
        provider = self.plugin.provider("builtin:second_derivative")
        for direction in ("X", "Y", "E"):
            with patch.object(
                self.plugin.runtime, "_ask_derivative_axis", return_value=direction
            ) as ask_direction:
                receipt = self.plugin.runtime.create_second_derivative(
                    home.page_id, open_view=False, activate=False
                )
            self.assertTrue(ask_direction.called)
            self.assertTrue(receipt.ok, receipt.message)
            page = workspace.get_page(receipt.page_id)
            self.assertEqual(page.page_kind, "builtin:second_derivative")
            params = page.provenance["params"]
            self.assertEqual(params["derivative_axis"], direction)
            self.assertEqual(params["source_view"], "3d")
            self.assertIn(f"[3D-{direction}方向]", page.title)
            snapshot = provider.compute_render_model(page, data, _Cancel())
            self.assertEqual(snapshot.kind, DataKind.VOLUME_3D)
            self.assertEqual(snapshot.array.shape, fixture["data"].shape[:3])
            deviation = float(np.max(np.abs(snapshot.array - 2.0)))
            self.assertLess(deviation, 1e-4)
            self.assertEqual([axis.role for axis in snapshot.axes[:3]], ["X", "Y", "E"])
            np.testing.assert_allclose(snapshot.axes[0].values, fixture["kx"])
            np.testing.assert_allclose(snapshot.axes[1].values, fixture["ky"])
            np.testing.assert_allclose(snapshot.axes[2].values, fixture["E"])
            exported = provider.export_payload(page, "npz", data)
            with np.load(io.BytesIO(exported.data)) as archive:
                np.testing.assert_allclose(archive["sample"], 2.0, atol=1e-4)
                self.assertEqual(archive["derivative_axis"].tolist(), [direction])
                self.assertEqual(archive["sample"].shape, fixture["data"].shape[:3])
        # 显式指定方向不弹对话
        with patch.object(
            self.plugin.runtime, "_ask_derivative_axis", side_effect=AssertionError
        ):
            explicit = self.plugin.runtime.create_second_derivative(
                home.page_id,
                derivative_axis="Y",
                open_view=False,
                activate=False,
            )
        self.assertTrue(explicit.ok, explicit.message)
        # 阈值：高于曲率全零；页内改阈值经参数写回同步重算
        high = self.plugin.runtime.create_second_derivative(
            home.page_id,
            derivative_axis="E",
            threshold=1e9,
            open_view=False,
            activate=False,
        )
        self.assertTrue(high.ok, high.message)
        high_page = workspace.get_page(high.page_id)
        clamped = provider.compute_render_model(high_page, data, _Cancel())
        np.testing.assert_array_equal(clamped.array, np.zeros_like(clamped.array))
        updated = self.plugin.runtime.set_second_derivative_threshold(
            explicit.page_id, threshold=2.5
        )
        self.assertTrue(updated.ok, updated.message)
        explicit_page = workspace.get_page(explicit.page_id)
        self.assertEqual(
            float(explicit_page.provenance["params"]["second_derivative_params"]["threshold"]),
            2.5,
        )
        self.assertEqual(explicit_page.provenance["params"]["derivative_axis"], "Y")
        clamped2 = provider.compute_render_model(explicit_page, data, _Cancel())
        np.testing.assert_array_equal(clamped2.array, np.zeros_like(clamped2.array))
        reset = self.plugin.runtime.set_second_derivative_threshold(
            explicit.page_id, threshold=0.0
        )
        self.assertTrue(reset.ok, reset.message)
        restored = provider.compute_render_model(
            workspace.get_page(explicit.page_id), data, _Cancel()
        )
        np.testing.assert_allclose(restored.array, 2.0, atol=1e-4)
        # 非求导轴变化无响应：数据 = -(Y^2)，沿 X 求导应为 0、沿 Y 为 2
        axis_fixture = write_axis_curvature_4d(self.tmp_root / "curv_y.npz", "Y")
        axis_home = self.make_home(self.load(axis_fixture, name="Y 曲率"))
        for direction, expected in (("X", 0.0), ("Y", 2.0)):
            with patch.object(
                self.plugin.runtime, "_ask_derivative_axis", return_value=direction
            ):
                receipt = self.plugin.runtime.create_second_derivative(
                    axis_home.page_id, open_view=False, activate=False
                )
            self.assertTrue(receipt.ok, receipt.message)
            page = workspace.get_page(receipt.page_id)
            snapshot = provider.compute_render_model(page, data, _Cancel())
            np.testing.assert_allclose(snapshot.array, expected, atol=1e-4)
        # 非法方向拒绝且不建页
        pages_before = len(workspace.list_pages())
        bad_direction = self.plugin.runtime.create_second_derivative(
            home.page_id, derivative_axis="Q", open_view=False, activate=False
        )
        self.assertFalse(bad_direction.ok)
        self.assertEqual(bad_direction.code, ErrorCode.INVALID_PARAMS.value)
        self.assertEqual(len(workspace.list_pages()), pages_before)

    # ------------------------------------------------------------------ G5-017
    def test_g5_017_threshold_control_writes_back_and_syncs_render_export(self):
        workspace, data, _shell = self.boot()
        fixture = write_curvature_4d(self.tmp_root / "ctrl.npz")
        source_id = self.load(fixture, name="阈值控件")
        home = self.make_home(source_id)
        sliced = self.shell.execute_command(
            "builtin.slicing:slice_three_directions", source_page_id=home.page_id
        )
        target = None
        for item in tuple(sliced.result or ()):
            candidate = workspace.get_page(item.page_id)
            if int(candidate.provenance["params"].get("axis_index", -1)) in (0, 1):
                target = candidate
                break
        self.assertIsNotNone(target)
        receipt = self.plugin.runtime.create_second_derivative(
            target.page_id, open_view=False, activate=False
        )
        self.assertTrue(receipt.ok, receipt.message)
        page = workspace.get_page(receipt.page_id)
        provider = self.plugin.provider("builtin:second_derivative")
        baseline = provider.compute_render_model(page, data, _Cancel())
        self.assertGreater(float(np.max(np.abs(baseline.array))), 0.0)
        # 槽位贡献：只在二阶导页可见
        slots = {
            getattr(item, "item_id", ""): item
            for item in self.ctx.contributions(EXT_UI_SLOTS)
        }
        slot = slots["builtin.spectral_analysis:second_derivative_threshold"]
        self.assertEqual(slot.slot_id, "sidebar.right.cards")
        self.assertTrue(
            slot.when.matches(WorkspaceContext(page_kind="builtin:second_derivative"))
        )
        self.assertFalse(slot.when.matches(WorkspaceContext(page_kind="builtin:home")))
        # 控件工厂与写回
        activated = workspace.activate_page(page.page_id)
        self.assertTrue(activated.ok, activated.message)
        self.assertTrue(callable(slot.widget_factory))
        card = slot.widget_factory(None, self.ctx)
        self.assertEqual(type(card).__name__, "SecondDerivativeThresholdCard")
        self.assertTrue(hasattr(card, "threshold_spin"))
        self.assertTrue(hasattr(card, "threshold_slider"))
        self.addCleanup(card.dispose)
        self.assertTrue(card.isEnabled())
        self.assertAlmostEqual(card.current_threshold(), 0.0)
        card.threshold_spin.setValue(1e9)
        updated_page = workspace.get_page(page.page_id)
        self.assertEqual(
            float(updated_page.provenance["params"]["second_derivative_params"]["threshold"]),
            1e9,
        )
        clamped = provider.compute_render_model(updated_page, data, _Cancel())
        np.testing.assert_array_equal(clamped.array, np.zeros_like(clamped.array))
        exported = provider.export_payload(updated_page, "npz", data)
        with np.load(io.BytesIO(exported.data)) as archive:
            self.assertAlmostEqual(float(archive["threshold"]), 1e9)
            np.testing.assert_array_equal(
                archive["sample"], np.zeros_like(archive["sample"])
            )
        # 滑块归零 -> 阈值回 0，渲染恢复
        card.threshold_slider.setValue(0)
        restored_page = workspace.get_page(page.page_id)
        self.assertEqual(
            float(restored_page.provenance["params"]["second_derivative_params"]["threshold"]),
            0.0,
        )
        restored = provider.compute_render_model(restored_page, data, _Cancel())
        np.testing.assert_allclose(restored.array, baseline.array, atol=1e-9)
        # 外部参数更新后控件同步
        workspace.update_page_params(
            page.page_id,
            {"threshold": 2.0, "second_derivative_params": {"threshold": 2.0}},
            recompute=False,
        )
        card.refresh_from_page()
        self.assertAlmostEqual(card.current_threshold(), 2.0)

    # ------------------------------------------------------------------ G5-020
    def test_g5_020_log_curve_generic_and_reject_illegal_comparisons(self):
        workspace, data, _shell = self.boot()
        source_id = self.load(write_synthetic_4d(self.tmp_root / "log_src.npz"))
        pages_before = len(workspace.list_pages())
        curve_params = {
            "base_curve": {
                "curve_kind": "builtin:generic_curve",
                "curve_id": "fit-7",
                "title": "外部结果",
                "source_title": "来源",
                "label": "拟合",
                "xlabel": "E (eV)",
                "x_axis_key": "E",
                "x_data": [-1.0, 0.0, 1.0, 2.0],
                "y_data": [1.0, 10.0, 100.0, 1000.0],
            }
        }
        receipt = workspace.create_page(
            "builtin:generic_curve",
            params=curve_params,
            title="通用曲线",
            open_view=False,
            activate=False,
        )
        self.assertTrue(receipt.ok, receipt.message)
        page = workspace.get_page(receipt.page_id)
        self.assertTrue(self.plugin.runtime.can_log_curve(page.page_id))
        log_receipt = self.plugin.runtime.apply_log_curve(
            page.page_id, open_view=False, activate=False
        )
        self.assertTrue(log_receipt.ok, log_receipt.message)
        log_page = workspace.get_page(log_receipt.page_id)
        self.assertEqual(log_page.page_kind, "builtin:log_curve")
        self.assertEqual(log_page.provenance["params"]["log_base"], "log10")
        self.assertEqual(log_page.provenance["params"]["base_curve"]["curve_id"], "fit-7")
        provider = self.plugin.provider("builtin:log_curve")
        context = provider.compute_context(log_page, data, _Cancel())
        self.assertEqual(context["view"], "1d")
        self.assertEqual(context["ylabel"], "log10(Intensity) (a.u.)")
        np.testing.assert_allclose(context["y_data"], [0.0, 1.0, 2.0, 3.0], atol=1e-12)
        exported = provider.export_payload(log_page, "npz", data)
        with np.load(io.BytesIO(exported.data)) as archive:
            np.testing.assert_allclose(archive["intensity"], [0.0, 1.0, 2.0, 3.0], atol=1e-12)
        # 非正值点 -> NaN，但仍有正值则允许
        mixed_params = {
            "base_curve": {
                "curve_kind": "builtin:generic_curve",
                "curve_id": "mixed",
                "title": "混合",
                "xlabel": "x",
                "x_data": [0.0, 1.0, 2.0],
                "y_data": [1.0, 0.0, 100.0],
            }
        }
        mixed = workspace.create_page(
            "builtin:generic_curve", params=mixed_params, title="混合曲线", open_view=False
        )
        mixed_log = self.plugin.runtime.apply_log_curve(
            mixed.page_id, open_view=False, activate=False
        )
        self.assertTrue(mixed_log.ok, mixed_log.message)
        mixed_context = provider.compute_context(
            workspace.get_page(mixed_log.page_id), data, _Cancel()
        )
        self.assertAlmostEqual(mixed_context["y_data"][0], 0.0)
        self.assertTrue(np.isnan(mixed_context["y_data"][1]))
        self.assertAlmostEqual(mixed_context["y_data"][2], 2.0)
        # 全非正 generic_curve 拒绝
        negative_params = {
            "base_curve": {
                "curve_kind": "builtin:generic_curve",
                "title": "负",
                "xlabel": "x",
                "x_data": [0.0, 1.0, 2.0],
                "y_data": [-1.0, -2.0, -3.0],
            }
        }
        negative = workspace.create_page(
            "builtin:generic_curve", params=negative_params, title="负曲线", open_view=False
        )
        pages_before = len(workspace.list_pages())
        rejected = self.plugin.runtime.apply_log_curve(
            negative.page_id, open_view=False, activate=False
        )
        self.assertFalse(rejected.ok)
        self.assertEqual(rejected.code, ErrorCode.INVALID_PARAMS.value)
        self.assertEqual(len(workspace.list_pages()), pages_before)
        # 比较页：一条有效 + 一条全非正 -> 整体拒绝（1.x 规则）
        def curve(curve_id, y_values):
            return {
                "curve_kind": "builtin:edc_curve",
                "curve_id": curve_id,
                "title": curve_id,
                "xlabel": "E (eV)",
                "x_axis_key": "E",
                "x_data": [0.0, 1.0, 2.0],
                "y_data": list(y_values),
            }
        compare_params = {
            "comparison_kind": "builtin:edc_curve",
            "base_curve": curve("valid", [1.0, 10.0, 100.0]),
            "overlay_curves": [curve("all-negative", [-1.0, -2.0, -3.0])],
            "x_match_policy": "shared",
        }
        compare = workspace.create_page(
            "builtin:curve_comparison_1d",
            source_id=source_id,
            params=compare_params,
            title="比较",
            open_view=False,
        )
        self.assertTrue(compare.ok, compare.message)
        pages_before = len(workspace.list_pages())
        rejected_cmp = self.plugin.runtime.apply_log_curve(
            compare.page_id, open_view=False, activate=False
        )
        self.assertFalse(rejected_cmp.ok)
        self.assertEqual(rejected_cmp.code, ErrorCode.INVALID_PARAMS.value)
        self.assertIn("正值", rejected_cmp.message)
        self.assertEqual(len(workspace.list_pages()), pages_before)
        # 两条均有效 -> 生成双曲线对数页
        good_compare_params = {
            "comparison_kind": "builtin:edc_curve",
            "base_curve": curve("a", [1.0, 10.0, 100.0]),
            "overlay_curves": [curve("b", [10.0, 100.0, 1000.0])],
            "x_match_policy": "shared",
        }
        good_compare = workspace.create_page(
            "builtin:curve_comparison_1d",
            source_id=source_id,
            params=good_compare_params,
            title="比较 2",
            open_view=False,
        )
        good_log = self.plugin.runtime.apply_log_curve(
            good_compare.page_id, open_view=False, activate=False
        )
        self.assertTrue(good_log.ok, good_log.message)
        good_context = provider.compute_context(
            workspace.get_page(good_log.page_id), data, _Cancel()
        )
        self.assertEqual(good_context["view"], "1d_comparison")
        self.assertEqual(len(good_context["curves"]), 2)
        np.testing.assert_allclose(good_context["curves"][0]["y_data"], [0.0, 1.0, 2.0], atol=1e-12)
        np.testing.assert_allclose(good_context["curves"][1]["y_data"], [1.0, 2.0, 3.0], atol=1e-12)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
