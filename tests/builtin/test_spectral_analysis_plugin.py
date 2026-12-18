# -*- coding: utf-8 -*-
"""builtin.spectral_analysis 2.0 插件验收：注册、数值等价、裁剪/增强/翻转与曲线操作。"""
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
from PyQt5.QtGui import QImage
from PyQt5.QtWidgets import QApplication

from bandscope.builtin.spectral_analysis.common import (
    curves_context,
    map_context,
    normalize_curves,
    normalize_map,
    value_label_text,
)
from bandscope.contracts.data import DataKind
from bandscope.contracts.errors import ContractError, ErrorCode
from bandscope.contracts.services import (
    CORE_CANVAS,
    CORE_DATA,
    CORE_SHELL,
    CORE_WORKSPACE,
    EXT_AGENT_TOOLS,
    EXT_PAGE_TYPES,
    EXT_UI_SLOTS,
)
from bandscope.contracts.ui import WorkspaceContext
from bandscope.core.crop_model import (
    CropSelection,
    index_interval,
    selection_grid_mask,
    selections_union_mask,
)
from bandscope.core.display_style import new_display_style
from bandscope.kernel.lifecycle import KernelRuntime
from bandscope.processing.compute_backends import CpuComputeBackend
from bandscope.processing.edc import integrate_edc
from bandscope.processing.scientific_analysis import (
    Snapshot as LegacySnapshot,
    measure as legacy_measure,
)

from tests.integration._v2_slice_support import write_synthetic_4d

PAGE_KINDS = (
    "builtin:edc_curve",
    "builtin:slice_dos",
    "builtin:energy_dos",
    "builtin:second_derivative",
    "builtin:curve_comparison_1d",
    "builtin:log_curve",
    "builtin:generic_curve",
    "builtin:generic_curves",
    "builtin:generic_map2d",
)


def ensure_app() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication(sys.argv[:1])
    return app


def process_events(app: QApplication, rounds: int = 3) -> None:
    for _ in range(rounds):
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        app.processEvents()


def write_curvature_4d(path: Path, *, shape=(5, 6, 7, 2)) -> dict:
    """已知曲率合成 4D：每个方向 i 满足 -d2I/dq2 = 2（物理坐标，非索引）。"""
    nx, ny, ne, nt = (int(v) for v in shape)
    kx = np.linspace(-1.0, 1.0, nx, dtype=np.float64)
    ky = np.linspace(-2.0, 2.0, ny, dtype=np.float64)
    energy = np.linspace(-1.5, 1.5, ne, dtype=np.float64)
    frame = -(
        kx[:, None, None] ** 2 + ky[None, :, None] ** 2 + energy[None, None, :] ** 2
    )
    data = np.empty((nx, ny, ne, nt), dtype=np.float64)
    for index in range(nt):
        data[..., index] = frame * (1.0 + index)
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
    return {"path": path, "data": data, "kx": kx, "ky": ky, "E": energy, "scan": scan, "shape": tuple(shape)}


def write_static_3d(path: Path) -> dict:
    shape = (4, 3, 5)
    data = (np.arange(np.prod(shape), dtype=np.float32).reshape(shape) * 0.25 + 1.0).astype(np.float32)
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




def decode_png_rgba(data: bytes) -> np.ndarray:
    image = QImage()
    if not image.loadFromData(bytes(data), "PNG"):
        raise AssertionError("PNG 载荷无法解码")
    converted = image.convertToFormat(QImage.Format_RGBA8888)
    width = converted.width()
    height = converted.height()
    bits = converted.constBits()
    buffer = np.frombuffer(bits.asstring(converted.byteCount()), dtype=np.uint8)
    return buffer.reshape((height, converted.bytesPerLine()))[:, : width * 4].reshape((height, width, 4))


def png_from_figure(figure) -> bytes:
    from matplotlib.backends.backend_agg import FigureCanvasAgg

    FigureCanvasAgg(figure)
    buffer = io.BytesIO()
    figure.savefig(buffer, format="png", dpi=600)
    return buffer.getvalue()


def fixture_coords(fixture: dict) -> dict:
    return {
        "X": fixture["kx"],
        "Y": fixture["ky"],
        "E": fixture["E"],
        "delay": fixture["scan"],
    }


def selection_index_ranges(selection: CropSelection, fixture: dict) -> dict:
    coords = fixture_coords(fixture)
    result = {}
    for index, key in enumerate(("X", "Y", "E")):
        low, high = selection.bounds[2 * index : 2 * index + 2]
        interval = index_interval(coords[key], low, high)
        if interval is None:
            raise AssertionError(f"选区 {key} 范围无交集")
        result[key] = interval
    return result


def legacy_profile_oracle(fixture: dict, ranges: dict):
    coords = fixture_coords(fixture)
    source = LegacySnapshot(fixture["data"], coords, (0, 0), True)
    measurement = legacy_measure(
        source,
        {
            "operation": "profile",
            "axis": "E",
            "ranges": {key: [int(low), int(high)] for key, (low, high) in ranges.items()},
            "units": "index",
        },
    )
    return np.asarray(measurement.coordinates), np.asarray(measurement.values)


def legacy_scan_oracle(fixture: dict, boxes: list, *, e_range=(0, None)):
    coords = fixture_coords(fixture)
    max_e = int(fixture["data"].shape[2] - 1)
    e_low, e_high = e_range if e_range[1] is not None else (0, max_e)
    source = LegacySnapshot(fixture["data"], coords, (0, 0), True)
    measurement = legacy_measure(
        source,
        {
            "operation": "scan",
            "roi_axes": ["X", "Y"],
            "boxes": [[int(v) for v in box] for box in boxes],
            "ranges": {"E": [int(e_low), int(e_high)]},
            "units": "index",
        },
    )
    return np.asarray(measurement.values), np.asarray(measurement.coordinates)


def box3d_from_indices(fixture: dict, x_range, y_range, e_range) -> CropSelection:
    coords = fixture_coords(fixture)
    bounds = []
    for key, indices in zip(("X", "Y", "E"), (x_range, y_range, e_range)):
        values = np.asarray(coords[key], dtype=np.float64)
        low = float(values[int(indices[0])])
        high = float(values[int(indices[1])])
        bounds.extend(sorted((low, high)))
    return CropSelection("3d", ("X", "Y", "E"), tuple(bounds))


def box2d_from_indices(fixture: dict, axes, ranges) -> CropSelection:
    coords = fixture_coords(fixture)
    bounds = []
    for key, indices in zip(axes, ranges):
        values = np.asarray(coords[key], dtype=np.float64)
        low = float(values[int(indices[0])])
        high = float(values[int(indices[1])])
        bounds.extend(sorted((low, high)))
    return CropSelection("2d", tuple(axes), tuple(bounds))


class _Cancel:
    cancelled = False

    def cancel(self):
        return None

    def raise_if_cancelled(self):
        return None


class SpectralAnalysisPluginTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="bandscope-spectral-")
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
        self.assertIn("builtin.spectral_analysis", receipt.activated)
        instance = runtime.active_instance("builtin.spectral_analysis")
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

    def make_home(self, workspace, source_id, params=None, *, open_view=False, activate=False):
        receipt = workspace.create_page(
            "builtin:home",
            source_id=source_id,
            params=dict(params or {"frame_index": 0}),
            title="主页",
            open_view=open_view,
            activate=activate,
        )
        self.assertTrue(receipt.ok, receipt.message)
        return workspace.get_page(receipt.page_id)

    def open_home(self, workspace, source_id):
        receipt = workspace.create_page(
            "builtin:home",
            source_id=source_id,
            params={"frame_index": 0},
            title="主页",
            open_view=True,
            activate=True,
        )
        self.assertTrue(receipt.ok, receipt.message)
        return workspace.get_page(receipt.page_id), receipt.view_id

    def _selection_controller(self, runtime):
        crop_plugin = runtime.active_instance("builtin.crop_selection").plugin
        return crop_plugin._manager.selection_controller

    def set_selections(self, runtime, shell, view_id, selections):
        entries = []
        controller = None
        for selection in selections:
            added = shell.execute_command(
                "builtin.crop_selection:add_selection", view_id=view_id
            )
            self.assertTrue(added.ok, added.message)
            payload = added.result
            self.assertTrue(isinstance(payload, dict) and payload.get("ok"), payload)
            selection_id = int(payload["selection_id"])
            if controller is None:
                controller = self._selection_controller(runtime)
            self.assertTrue(
                controller.update_selection(selection_id, selection),
                f"更新选区 {selection_id} 几何失败",
            )
            entries.append({"selection_id": str(selection_id), "selection": selection})
        listed = shell.execute_command(
            "builtin.crop_selection:list_selections", view_id=view_id
        )
        self.assertTrue(listed.ok, listed.message)
        self.assertTrue(listed.result.get("ok"), listed.result)
        return list(listed.result.get("entries") or ())

    # ------------------------------------------------------------------ 注册面
    def test_registration_page_types_slots_agent_tools_and_commands(self):
        _workspace, _data, _canvas, shell = self.boot()
        kinds = {getattr(item, "page_kind", None) for item in self.ctx.contributions(EXT_PAGE_TYPES)}
        self.assertTrue(set(PAGE_KINDS).issubset(kinds), kinds)
        slots = {
            getattr(item, "item_id", ""): item
            for item in self.ctx.contributions(EXT_UI_SLOTS)
            if str(getattr(item, "item_id", "")).startswith("builtin.spectral_analysis:")
        }
        expected = {
            "builtin.spectral_analysis:edc": ("canvas.selection_toolbar", "anchor:sel.edc", None),
            "builtin.spectral_analysis:slice_dos": ("canvas.selection_toolbar", "anchor:sel.slice_dos", None),
            "builtin.spectral_analysis:energy_dos": ("canvas.context_menu", "anchor:ctx.analysis_submenu", 10.0),
            "builtin.spectral_analysis:second_derivative": ("canvas.context_menu", "anchor:ctx.analysis_submenu", 40.0),
            "builtin.spectral_analysis:copy_curve": ("canvas.context_menu", "anchor:ctx.curve_ops", 10.0),
            "builtin.spectral_analysis:paste_curve": ("canvas.context_menu", "anchor:ctx.curve_ops", 20.0),
            "builtin.spectral_analysis:log_curve": ("canvas.context_menu", "anchor:ctx.curve_ops", 30.0),
        }
        for item_id, (slot_id, anchor_id, order) in expected.items():
            item = slots.get(item_id)
            self.assertIsNotNone(item, item_id)
            self.assertEqual(item.slot_id, slot_id, item_id)
            self.assertIsNotNone(item.anchor, item_id)
            self.assertEqual(item.anchor.relative_to, anchor_id, item_id)
            if order is not None:
                self.assertEqual(item.order, order, item_id)
            factory = item.action_factory
            self.assertIsNotNone(factory, item_id)
            self.assertIsNone(getattr(factory, "__self__", None), item_id)
            self.assertIsNone(getattr(factory, "__closure__", None), item_id)
        tools = {
            getattr(item, "tool_id", ""): item
            for item in self.ctx.contributions(EXT_AGENT_TOOLS)
            if str(getattr(item, "tool_id", "")).startswith("builtin.spectral_analysis:")
        }
        for tool_id in (
            "builtin.spectral_analysis:create_edc",
            "builtin.spectral_analysis:create_slice_dos",
            "builtin.spectral_analysis:create_energy_dos",
            "builtin.spectral_analysis:create_second_derivative",
            "builtin.spectral_analysis:copy_curve",
            "builtin.spectral_analysis:paste_curve",
            "builtin.spectral_analysis:log_curve",
        ):
            self.assertIn(tool_id, tools)
            self.assertTrue(callable(tools[tool_id].handler))
        # 命令已登记
        result = shell.execute_command("builtin.spectral_analysis:create_energy_dos", page_id=None)
        self.assertTrue(result.ok, result)

    # ------------------------------------------------------------------ EDC
    def test_edc_selection_numerical_equivalence_axis_label_and_metadata(self):
        workspace, data, _canvas, shell = self.boot()
        fixture, source_id = self.load_source(data)
        home, view_id = self.open_home(workspace, source_id)
        selection = box3d_from_indices(fixture, (0, 1), (0, 2), (1, 3))
        entries = self.set_selections(self.runtime, shell, view_id, [selection])
        self.assertEqual(len(entries), 1)
        receipt = self.plugin.runtime.create_edc(
            home.page_id, open_view=False, activate=False
        )
        self.assertTrue(receipt.ok, receipt.message)
        page = workspace.get_page(receipt.page_id)
        self.assertEqual(page.page_kind, "builtin:edc_curve")
        self.assertEqual(page.owner_plugin_id, "builtin.spectral_analysis")
        provider = self.plugin.provider("builtin:edc_curve")
        snapshot = provider.compute_render_model(page, data, _Cancel())
        self.assertEqual(snapshot.kind, DataKind.CURVE_1D)
        # 数值 oracle：旧共享纯库 scientific_analysis.measure 按同一 ROI 求和
        idx_ranges = selection_index_ranges(selection, fixture)
        expected_x, expected_y = legacy_profile_oracle(fixture, idx_ranges)
        np.testing.assert_allclose(snapshot.axes[0].values, expected_x)
        np.testing.assert_allclose(snapshot.array, expected_y, atol=1e-4)
        # 再用旧共享纯库 processing.edc.integrate_edc 回放同一选区
        coords_xyz = {key: fixture_coords(fixture)[key] for key in ("X", "Y", "E")}
        mask = selection_grid_mask(
            selection, coords_xyz, fixture["data"].shape[:3], rotation_angle=0.0
        )
        samples = np.where(mask)
        index_bounds = tuple(
            int(value)
            for axis in range(3)
            for value in (samples[axis].min(), samples[axis].max())
        )
        legacy_curve = integrate_edc(
            fixture["data"][..., 0], fixture["E"], index_bounds, valid_mask=mask
        )
        np.testing.assert_allclose(snapshot.axes[0].values, legacy_curve.energy)
        np.testing.assert_allclose(snapshot.array, legacy_curve.intensity, atol=1e-4)
        self.assertEqual(snapshot.axes[0].label, "Energy (eV)")
        self.assertEqual(snapshot.axes[1].label, "Intensity (a.u.)")
        self.assertEqual(snapshot.metadata.get("xlabel"), "Energy (eV)")
        self.assertEqual(snapshot.metadata.get("colormap"), "magma")
        self.assertEqual(snapshot.is_read_only, True)
        # 冻结快照：结果页参数包含 base_curve 与逐选区 curve_metadata
        params = page.provenance["params"]
        self.assertEqual(params["base_curve"]["x_axis_key"], "E")
        self.assertEqual(len(params["base_curve"]["x_data"]), expected_x.size)
        self.assertEqual(len(params["curve_metadata"]), 1)
        self.assertEqual(str(params["curve_metadata"][0].get("selection_id")), "1")
        self.assertEqual(params["source_page_id"], home.page_id)
        self.assertEqual(params["source_page_kind"], "home")
        for fmt in ("png", "pdf", "svg"):
            self.assertIn(fmt, provider.export_formats)
        png = provider.export_payload(page, "png", data)
        rgba = decode_png_rgba(png.data)
        self.assertEqual(rgba.ndim, 3)
        self.assertEqual(rgba.shape[2], 4)
        self.assertGreater(int(np.count_nonzero(rgba[:, :, :3] < 250)), 100)

    def test_edc_no_selection_rejected_and_multi_roi_builds_comparison(self):
        workspace, data, _canvas, shell = self.boot()
        fixture, source_id = self.load_source(data)
        # 无选区：按旧 NO_SELECTIONS 语义明确拒绝，不静默对整块上下文求和
        empty_home = self.make_home(workspace, source_id)
        pages_before = len(list(workspace.list_pages()))
        rejected = self.plugin.runtime.create_edc(
            empty_home.page_id, open_view=False, activate=False
        )
        self.assertFalse(rejected.ok)
        self.assertEqual(rejected.code, "no_selections")
        self.assertIn("选区", rejected.message)
        self.assertEqual(len(list(workspace.list_pages())), pages_before)
        # 多选区：逐框积分生成 curve_comparison_1d（per_curve + 逐选区元数据）
        home, view_id = self.open_home(workspace, source_id)
        sel1 = box3d_from_indices(fixture, (0, 1), (0, 2), (0, 4))
        sel2 = box3d_from_indices(fixture, (2, 3), (1, 2), (1, 3))
        entries = self.set_selections(self.runtime, shell, view_id, [sel1, sel2])
        self.assertEqual(len(entries), 2)
        receipt = self.plugin.runtime.create_edc(
            home.page_id, open_view=False, activate=False
        )
        self.assertTrue(receipt.ok, receipt.message)
        page = workspace.get_page(receipt.page_id)
        self.assertEqual(page.page_kind, "builtin:curve_comparison_1d")
        params = page.provenance["params"]
        self.assertEqual(params.get("x_match_policy"), "per_curve")
        self.assertEqual(len(params.get("curve_metadata") or ()), 2)
        self.assertEqual(
            [str(item.get("selection_id")) for item in params["curve_metadata"]],
            ["1", "2"],
        )
        provider = self.plugin.provider("builtin:curve_comparison_1d")
        context = provider.compute_context(page, data, _Cancel())
        self.assertEqual(context["view"], "1d_comparison")
        self.assertEqual(len(context["curves"]), 2)
        for curve, selection in zip(context["curves"], (sel1, sel2)):
            idx_ranges = selection_index_ranges(selection, fixture)
            expected_x, expected_y = legacy_profile_oracle(fixture, idx_ranges)
            np.testing.assert_allclose(curve["x_data"], expected_x)
            np.testing.assert_allclose(curve["y_data"], expected_y, atol=1e-4)
        exported = provider.export_payload(page, "npz", data)
        with np.load(io.BytesIO(exported.data)) as archive:
            self.assertIn("intensity_1", archive.files)
            self.assertIn("intensity_2", archive.files)
            np.testing.assert_allclose(
                archive["intensity_1"], context["curves"][0]["y_data"], atol=1e-4
            )
            np.testing.assert_allclose(
                archive["intensity_2"], context["curves"][1]["y_data"], atol=1e-4
            )
        png = provider.export_payload(page, "png", data)
        self.assertEqual(decode_png_rgba(png.data).shape[2], 4)

    def test_curve_comparison_shared_energy_csv_layout_and_direct_export(self):
        from bandscope.builtin.export import direct as direct_support
        from bandscope.builtin.spectral_analysis.exporting import build_1d_model
        from bandscope.core.result_1d import LAYOUT_CURVES, LAYOUT_INDEXED, curves_export_layout

        workspace, data, _canvas, shell = self.boot()
        fixture, source_id = self.load_source(data)
        home, view_id = self.open_home(workspace, source_id)
        selection = box3d_from_indices(fixture, (0, 3), (0, 2), (0, 4))
        self.set_selections(self.runtime, shell, view_id, [selection])
        edc_receipt = self.plugin.runtime.create_edc(
            home.page_id, open_view=False, activate=False
        )
        self.assertTrue(edc_receipt.ok, edc_receipt.message)
        edc_page = workspace.get_page(edc_receipt.page_id)
        self.plugin.runtime.copy_curve(edc_page.page_id)
        paste_receipt = self.plugin.runtime.paste_curve(
            edc_page.page_id, open_view=False, activate=False
        )
        self.assertTrue(paste_receipt.ok, paste_receipt.message)
        comp_page = workspace.get_page(paste_receipt.page_id)
        self.assertEqual(comp_page.page_kind, "builtin:curve_comparison_1d")
        # 单选区 EDC 粘贴默认 per_curve；显式切换为共享横轴策略（各曲线能量轴相同）。
        shared_update = workspace.update_page_params(
            comp_page.page_id, {"x_match_policy": "shared"}
        )
        self.assertTrue(shared_update.ok, shared_update.message)
        comp_page = workspace.get_page(comp_page.page_id)
        self.assertEqual(comp_page.provenance["params"].get("x_match_policy"), "shared")
        provider = self.plugin.provider("builtin:curve_comparison_1d")
        context = provider.compute_context(comp_page, data, _Cancel())
        self.assertEqual(len(context["curves"]), 2)
        np.testing.assert_array_equal(
            context["curves"][0]["x_data"], context["curves"][1]["x_data"]
        )
        model = build_1d_model(comp_page, context)
        self.assertEqual(model.export_layout, LAYOUT_CURVES)
        self.assertEqual(curves_export_layout(context), LAYOUT_CURVES)

        ctx = self.runtime.active_instance("builtin.export").context
        path = self.tmp_root / "shared-energy.csv"
        outcome = direct_support.export_1d_result(
            ctx,
            direct_support.Result1DExportRequest(
                page_id=comp_page.page_id, output_path=str(path),
                kind="data", fmt="csv", shared_energy_csv=True,
            ),
        )
        self.assertTrue(outcome.ok, outcome.error_message)
        payload = provider.export_payload(comp_page, "csv", data)
        text = path.read_text(encoding="utf-8")
        self.assertEqual(text, payload.text)
        lines = text.splitlines()
        self.assertTrue(lines[0].startswith("E,"), lines[0])
        self.assertEqual(len(lines), 1 + len(context["curves"][0]["x_data"]))
        for row in lines[1:]:
            self.assertEqual(len(row.split(",")), 3)
        # 首列能量，其余每条曲线一列（与共享能量列形态一致）。
        first = [float(value) for value in lines[1].split(",")]
        np.testing.assert_allclose(first[0], context["curves"][0]["x_data"][0], rtol=1e-9)
        np.testing.assert_allclose(first[1], context["curves"][0]["y_data"][0], rtol=1e-9)
        np.testing.assert_allclose(first[2], context["curves"][1]["y_data"][0], rtol=1e-9)

        # per_curve 布局为 LAYOUT_INDEXED：shared_energy_csv 必须显式拒绝，不静默降级。
        updated = workspace.update_page_params(
            comp_page.page_id, {"x_match_policy": "per_curve"}
        )
        self.assertTrue(updated.ok, updated.message)
        per_page = workspace.get_page(comp_page.page_id)
        per_context = provider.compute_context(per_page, data, _Cancel())
        self.assertEqual(build_1d_model(per_page, per_context).export_layout, LAYOUT_INDEXED)
        self.assertEqual(curves_export_layout(per_context), LAYOUT_INDEXED)
        rejected_path = self.tmp_root / "shared-energy-indexed.csv"
        rejected = direct_support.export_1d_result(
            ctx,
            direct_support.Result1DExportRequest(
                page_id=per_page.page_id, output_path=str(rejected_path),
                kind="data", fmt="csv", shared_energy_csv=True,
            ),
        )
        self.assertFalse(rejected.ok)
        self.assertEqual(rejected.error_code, direct_support.UNSUPPORTED_FORMAT)
        self.assertIn("shared_energy_csv", rejected.error_message)
        self.assertFalse(rejected_path.exists())
    def test_edc_from_axis_integral_page_uses_2d_selection(self):
        workspace, data, _canvas, shell = self.boot()
        fixture, source_id = self.load_source(data)
        home = self.make_home(workspace, source_id)
        result = shell.execute_command(
            "builtin.slicing:slice_three_directions", source_page_id=home.page_id
        )
        self.assertTrue(result.ok, result)
        target = None
        for item in tuple(result.result or ()):
            candidate = workspace.get_page(item.page_id)
            if int(candidate.provenance["params"].get("axis_index", -1)) == 2:
                target = candidate
                break
        self.assertIsNotNone(target)
        views = [
            view
            for view in workspace.list_views()
            if str(getattr(view, "page_id", "")) == target.page_id
        ]
        self.assertTrue(views)
        view_id = str(views[0].view_id)
        selection = box2d_from_indices(fixture, ("X", "Y"), ((0, 1), (0, 2)))
        self.set_selections(self.runtime, shell, view_id, [selection])
        receipt = self.plugin.runtime.create_edc(
            target.page_id, open_view=False, activate=False
        )
        self.assertTrue(receipt.ok, receipt.message)
        page = workspace.get_page(receipt.page_id)
        self.assertEqual(page.page_kind, "builtin:edc_curve")
        provider = self.plugin.provider("builtin:edc_curve")
        snapshot = provider.compute_render_model(page, data, _Cancel())
        ranges = {"X": (0, 1), "Y": (0, 2), "E": (0, int(fixture["E"].size - 1))}
        expected_x, expected_y = legacy_profile_oracle(fixture, ranges)
        np.testing.assert_allclose(snapshot.axes[0].values, expected_x)
        np.testing.assert_allclose(snapshot.array, expected_y, atol=1e-4)
        self.assertEqual(page.provenance["params"].get("source_page_kind"), "axis_integral")

    # ------------------------------------------------------------------ Slice DOS
    def test_slice_dos_numerical_equivalence_and_static_rejection(self):
        workspace, data, _canvas, shell = self.boot()
        fixture, source_id = self.load_source(data)
        home = self.make_home(workspace, source_id)
        receipt = self.plugin.runtime.create_slice_dos(
            home.page_id, open_view=False, activate=False
        )
        self.assertTrue(receipt.ok, receipt.message)
        page = workspace.get_page(receipt.page_id)
        self.assertEqual(page.page_kind, "builtin:slice_dos")
        provider = self.plugin.provider("builtin:slice_dos")
        snapshot = provider.compute_render_model(page, data, _Cancel())
        nx, ny, ne = fixture["data"].shape[:3]
        expected, coordinates = legacy_scan_oracle(
            fixture, [[0, nx - 1, 0, ny - 1]]
        )
        self.assertEqual(snapshot.axes[0].label, "Delay (fs)")
        np.testing.assert_allclose(snapshot.axes[0].values, fixture["scan"])
        np.testing.assert_allclose(snapshot.axes[0].values, coordinates)
        np.testing.assert_allclose(snapshot.array, expected, atol=1e-3)
        # 静态三维（无扫描轴）拒绝
        static = write_static_3d(self.tmp_root / "static3d.npz")
        load = data.load_source(str(static["path"]), display_name="静态 3D")
        self.assertTrue(load.ok, load.message)
        static_home = self.make_home(workspace, load.source_id)
        pages_before = len(workspace.list_pages())
        bad = self.plugin.runtime.create_slice_dos(
            static_home.page_id, open_view=False, activate=False
        )
        self.assertFalse(bad.ok)
        self.assertEqual(bad.code, ErrorCode.INPUT_UNAVAILABLE.value)
        self.assertIn("扫描", bad.message)
        self.assertEqual(len(workspace.list_pages()), pages_before)
        # 4D 单帧（shape[3] <= 1）同样拒绝且不建页
        single_fixture = write_synthetic_4d(
            self.tmp_root / "single_frame.npz", shape=(4, 3, 5, 1)
        )
        single_load = data.load_source(str(single_fixture["path"]), display_name="单帧 4D")
        self.assertTrue(single_load.ok, single_load.message)
        single_home = self.make_home(workspace, single_load.source_id)
        pages_before = len(workspace.list_pages())
        single_bad = self.plugin.runtime.create_slice_dos(
            single_home.page_id, open_view=False, activate=False
        )
        self.assertFalse(single_bad.ok)
        self.assertEqual(single_bad.code, ErrorCode.INPUT_UNAVAILABLE.value)
        self.assertIn("扫描", single_bad.message)
        self.assertEqual(len(workspace.list_pages()), pages_before)
        # 2D 轴积分页：无选区 / 错误 axes 选区均拒绝且不建页
        sliced = shell.execute_command(
            "builtin.slicing:slice_three_directions", source_page_id=home.page_id
        )
        self.assertTrue(sliced.ok, sliced.message)
        target = None
        for item in tuple(sliced.result or ()):
            candidate = workspace.get_page(item.page_id)
            if int(candidate.provenance["params"].get("axis_index", -1)) == 2:
                target = candidate
                break
        self.assertIsNotNone(target)
        pages_before = len(workspace.list_pages())
        no_selection = self.plugin.runtime.create_slice_dos(
            target.page_id, open_view=False, activate=False
        )
        self.assertFalse(no_selection.ok)
        self.assertEqual(no_selection.code, ErrorCode.INPUT_UNAVAILABLE.value)
        self.assertIn("有效框选范围", no_selection.message)
        self.assertEqual(len(workspace.list_pages()), pages_before)
        views = [
            view
            for view in workspace.list_views()
            if str(getattr(view, "page_id", "")) == target.page_id
        ]
        self.assertTrue(views)
        view_id = str(views[0].view_id)
        wrong = box2d_from_indices(fixture, ("Y", "E"), ((0, 1), (0, 2)))
        self.set_selections(self.runtime, shell, view_id, [wrong])
        wrong_axes = self.plugin.runtime.create_slice_dos(
            target.page_id, open_view=False, activate=False
        )
        self.assertFalse(wrong_axes.ok)
        self.assertEqual(wrong_axes.code, ErrorCode.INPUT_UNAVAILABLE.value)
        self.assertIn("有效框选范围", wrong_axes.message)
        self.assertEqual(len(workspace.list_pages()), pages_before)
        # 正确 axes 与激活选区才成功，并与手算一致
        correct = box2d_from_indices(fixture, ("X", "Y"), ((0, 1), (0, 2)))
        self.set_selections(self.runtime, shell, view_id, [correct])
        good = self.plugin.runtime.create_slice_dos(
            target.page_id, open_view=False, activate=False
        )
        self.assertTrue(good.ok, good.message)
        self.assertEqual(len(workspace.list_pages()), pages_before + 1)
        good_page = workspace.get_page(good.page_id)
        params = target.provenance["params"]
        low = int(params.get("low", 0))
        up = int(params.get("up", low))
        low, up = sorted((low, up))
        data_raw = fixture["data"]
        frame_maps = data_raw[:, :, low : up + 1, :].sum(axis=2, dtype=np.float32)
        manually = np.array(
            [frame_maps[0:2, 0:3, t].sum(dtype=np.float64) for t in range(data_raw.shape[3])],
            dtype=np.float64,
        )
        good_snapshot = provider.compute_render_model(good_page, data, _Cancel())
        np.testing.assert_allclose(good_snapshot.array, manually, atol=1e-3)
        # T 入口锁定：扫描帧 <= 1 时禁用（与 slot min_scan_frames=2 一致）
        slots = {
            getattr(item, "item_id", ""): item
            for item in self.ctx.contributions(EXT_UI_SLOTS)
            if str(getattr(item, "item_id", "")).startswith("builtin.spectral_analysis:")
        }
        t_slot = slots["builtin.spectral_analysis:slice_dos"]
        self.assertIsNotNone(t_slot.enabled_when)
        base_ctx = dict(
            view_kind="3d",
            page_kind="builtin:home",
            has_source=True,
            page_params={"frame_index": 0},
            active_tool_ids=("builtin.crop_selection:selection",),
        )
        self.assertTrue(t_slot.when.matches(WorkspaceContext(**base_ctx)))
        self.assertFalse(t_slot.enabled_when.matches(WorkspaceContext(scan_frames=0, **base_ctx)))
        self.assertFalse(t_slot.enabled_when.matches(WorkspaceContext(scan_frames=1, **base_ctx)))
        self.assertTrue(t_slot.enabled_when.matches(WorkspaceContext(scan_frames=2, **base_ctx)))
        static_ctx = dict(base_ctx, has_source=True, scan_frames=0)
        self.assertFalse(t_slot.enabled_when.matches(WorkspaceContext(**static_ctx)))

    def test_slice_dos_uses_selection_union_mask(self):
        workspace, data, _canvas, shell = self.boot()
        fixture, source_id = self.load_source(data)
        home, view_id = self.open_home(workspace, source_id)
        sel1 = box3d_from_indices(fixture, (0, 2), (0, 1), (0, 4))
        sel2 = box3d_from_indices(fixture, (1, 3), (1, 2), (0, 4))
        entries = self.set_selections(self.runtime, shell, view_id, [sel1, sel2])
        self.assertEqual(len(entries), 2)
        receipt = self.plugin.runtime.create_slice_dos(
            home.page_id, open_view=False, activate=False
        )
        self.assertTrue(receipt.ok, receipt.message)
        page = workspace.get_page(receipt.page_id)
        provider = self.plugin.provider("builtin:slice_dos")
        snapshot = provider.compute_render_model(page, data, _Cancel())
        boxes = []
        for selection in (sel1, sel2):
            idx = selection_index_ranges(selection, fixture)
            boxes.append([idx["X"][0], idx["X"][1], idx["Y"][0], idx["Y"][1]])
        expected, _ = legacy_scan_oracle(fixture, boxes)
        np.testing.assert_allclose(snapshot.array, expected, atol=1e-3)
        # 直接回放旧版 selections_union_mask 掩膜积分
        coords = fixture_coords(fixture)
        shape = fixture["data"].shape[:3]
        context = {
            "view": "3d",
            "data": fixture["data"][..., 0],
            "coords": {key: coords[key] for key in ("X", "Y", "E")},
            "full_shape": shape,
            "data_bounds": (0, shape[0] - 1, 0, shape[1] - 1, 0, shape[2] - 1),
            "rotation_angle": 0.0,
            "crop_empty": False,
        }
        union_mask = selections_union_mask(context, [sel1, sel2], rotation_angle=0.0)
        coords_xyz = {key: coords[key] for key in ("X", "Y", "E")}
        per_selection = [
            selection_grid_mask(selection, coords_xyz, shape, rotation_angle=0.0)
            for selection in (sel1, sel2)
        ]
        np.testing.assert_array_equal(union_mask, per_selection[0] | per_selection[1])
        self.assertGreater(int(np.count_nonzero(per_selection[0] & per_selection[1])), 0)
        self.assertTrue(np.any(union_mask))
        self.assertLess(int(np.count_nonzero(union_mask)), int(union_mask.size))
        # 并集不是整块求和，也不是各框分别求和（重叠体素只算一次）
        whole, _ = legacy_scan_oracle(fixture, [[0, shape[0] - 1, 0, shape[1] - 1]])
        self.assertFalse(np.allclose(snapshot.array, whole))
        separate_first, _ = legacy_scan_oracle(fixture, [boxes[0]])
        separate_second, _ = legacy_scan_oracle(fixture, [boxes[1]])
        self.assertTrue(
            np.all(
                np.asarray(separate_first) + np.asarray(separate_second)
                > np.asarray(expected)
            )
        )
        self.assertEqual(page.provenance["params"]["x_axis_key"], "delay")
        for fmt in ("png", "pdf", "svg"):
            self.assertIn(fmt, provider.export_formats)
        slice_png = provider.export_payload(page, "png", data)
        self.assertEqual(decode_png_rgba(slice_png.data).shape[2], 4)

    def test_slice_dos_cropped_axis_integral_crop_uses_absolute_plot_bounds(self):
        workspace, data, _canvas, shell = self.boot()
        fixture, source_id = self.load_source(data, name="crop4d.npz", shape=(4, 5, 7, 2))
        home = self.make_home(workspace, source_id)
        params = {
            "axis_index": 0,
            "source_page_id": home.page_id,
            "source_3d": dict(home.provenance["params"], source_page_id=home.page_id),
            "low": 0,
            "up": 3,
            "mid": 1,
            "crop_rect": {"x_low": 1, "x_up": 3, "y_low": 2, "y_up": 5},
        }
        receipt = workspace.create_page(
            "builtin:axis_integral_crop",
            source_id=source_id,
            parent_page_id=home.page_id,
            params=params,
            title="X 积分裁剪页",
            open_view=True,
            activate=True,
        )
        self.assertTrue(receipt.ok, receipt.message)
        page = workspace.get_page(receipt.page_id)
        view_id = str(receipt.view_id)
        ky, energy = fixture["ky"], fixture["E"]
        bounds = []
        for low, high in ((ky[1], ky[3]), (energy[2], energy[5])):
            bounds.extend(sorted((float(low), float(high))))
        selection = CropSelection("2d", ("Y", "E"), tuple(bounds))
        entries = self.set_selections(self.runtime, shell, view_id, [selection])
        self.assertEqual(len(entries), 1)
        created = self.plugin.runtime.create_slice_dos(
            page.page_id, open_view=False, activate=False
        )
        self.assertTrue(created.ok, created.message)
        slice_page = workspace.get_page(created.page_id)
        provider = self.plugin.provider("builtin:slice_dos")
        snapshot = provider.compute_render_model(slice_page, data, _Cancel())
        raw = fixture["data"]
        # 轴积分页 (axis_index=0) 沿 X 求和；crop_rect 把可见区域裁到 Y 1..3、E 2..5；
        # 选区恰好覆盖可见裁剪区域，逐帧手算 = 原始 4D 对应体素的逐帧和。
        expected = np.array(
            [
                np.sum(raw[:, 1:4, 2:6, frame], dtype=np.float32).sum(dtype=np.float64)
                for frame in range(raw.shape[3])
            ],
            dtype=np.float64,
        )
        self.assertEqual(len(expected), 2)
        np.testing.assert_allclose(snapshot.array, expected, atol=1e-4, rtol=0)
        # 非零偏移若被忽略（从 0 开始切片）会得到不同结果。
        unshifted = np.array(
            [
                np.sum(raw[:, 0:3, 0:4, frame], dtype=np.float32).sum(dtype=np.float64)
                for frame in range(raw.shape[3])
            ],
            dtype=np.float64,
        )
        self.assertFalse(np.allclose(snapshot.array, unshifted, atol=1e-3))

    # ------------------------------------------------------------------ Energy DOS + 裁剪/裁空
    def test_energy_dos_numerical_equivalence_and_1d_crop_flip(self):
        workspace, data, _canvas, _shell = self.boot()
        fixture, source_id = self.load_source(data)
        home = self.make_home(workspace, source_id)
        receipt = self.plugin.runtime.create_energy_dos(
            home.page_id, open_view=False, activate=False
        )
        self.assertTrue(receipt.ok, receipt.message)
        page = workspace.get_page(receipt.page_id)
        provider = self.plugin.provider("builtin:energy_dos")
        snapshot = provider.compute_render_model(page, data, _Cancel())
        nx, ny, ne = fixture["data"].shape[:3]
        expected_x, expected = legacy_profile_oracle(
            fixture, {"X": (0, nx - 1), "Y": (0, ny - 1), "E": (0, ne - 1)}
        )
        np.testing.assert_allclose(snapshot.axes[0].values, expected_x)
        np.testing.assert_allclose(snapshot.axes[0].values, fixture["E"])
        np.testing.assert_allclose(snapshot.array, expected, atol=1e-4)
        # 1D 裁剪链（只保留 E ∈ [-0.8, 0.8]）
        region = CropSelection("1d", ("E", "Intensity (a.u.)"), (-0.8, 0.8, -1e9, 1e9))
        updated = workspace.update_page_params(
            receipt.page_id, {"crop_regions": [region.to_dict()]}
        )
        self.assertTrue(updated.ok, updated.message)
        cropped_page = workspace.get_page(receipt.page_id)
        cropped = provider.compute_render_model(cropped_page, data, _Cancel())
        np.testing.assert_allclose(cropped.axes[0].values, np.array([0.8, 0.0, -0.8]))
        self.assertEqual(cropped.array.size, 3)
        # 翻转为显示镜像（数据本身不重排），导出保持原始排列
        updated = workspace.update_page_params(
            receipt.page_id, {"crop_regions": [], "e_flipped": True}
        )
        self.assertTrue(updated.ok, updated.message)
        flipped_page = workspace.get_page(receipt.page_id)
        flipped = provider.compute_render_model(flipped_page, data, _Cancel())
        np.testing.assert_allclose(flipped.axes[0].values, -fixture["E"])
        np.testing.assert_allclose(flipped.array, expected, atol=1e-4)
        exported = provider.export_payload(flipped_page, "npz", data)
        with np.load(io.BytesIO(exported.data)) as archive:
            np.testing.assert_allclose(archive["E"], fixture["E"])
            np.testing.assert_allclose(archive["intensity"], expected, atol=1e-4)
        csv_payload = provider.export_payload(flipped_page, "csv", data)
        self.assertIn("E", csv_payload.text)
        for fmt in ("png", "pdf", "svg"):
            self.assertIn(fmt, provider.export_formats)
        energy_png = provider.export_payload(flipped_page, "png", data)
        self.assertEqual(decode_png_rgba(energy_png.data).shape[2], 4)

    # ------------------------------------------------------------------ 二阶导
    def test_second_derivative_matches_pure_algorithm_and_3d_directions(self):
        workspace, data, _canvas, shell = self.boot()
        fixture, source_id = self.load_source(data)
        home = self.make_home(workspace, source_id)
        # 3D 主页右键「二阶导」入口可用
        slots = {
            getattr(item, "item_id", ""): item
            for item in self.ctx.contributions(EXT_UI_SLOTS)
            if str(getattr(item, "item_id", "")).startswith("builtin.spectral_analysis:")
        }
        sd_slot = slots["builtin.spectral_analysis:second_derivative"]
        self.assertTrue(
            sd_slot.when.matches(
                WorkspaceContext(view_kind="3d", page_kind="builtin:home", has_source=True)
            )
        )
        # 已知曲率合成 4D（坐标间距非 1；若误用索引求导会得到 != 2）
        curve_fixture = write_curvature_4d(self.tmp_root / "curvature4d.npz")
        curve_load = data.load_source(str(curve_fixture["path"]), display_name="已知曲率 4D")
        self.assertTrue(curve_load.ok, curve_load.message)
        curve_home = self.make_home(workspace, curve_load.source_id)
        pages_before = len(workspace.list_pages())
        # 取消方向选择：不建页
        with patch.object(
            self.plugin.runtime, "_ask_derivative_axis", return_value=None
        ) as ask:
            cancelled = self.plugin.runtime.create_second_derivative(
                curve_home.page_id, open_view=False, activate=False
            )
        self.assertTrue(ask.called)
        self.assertFalse(cancelled.ok)
        self.assertEqual(cancelled.code, ErrorCode.CANCELLED.value)
        self.assertEqual(len(workspace.list_pages()), pages_before)
        # 选择 X / Y / E：三维结果均为 2（-d2/dq2 of -(qx^2+qy^2+qE^2)）
        provider3d = self.plugin.provider("builtin:second_derivative")
        for direction in ("X", "Y", "E"):
            with patch.object(
                self.plugin.runtime, "_ask_derivative_axis", return_value=direction
            ) as ask_direction:
                receipt3d = self.plugin.runtime.create_second_derivative(
                    curve_home.page_id, open_view=False, activate=False
                )
            self.assertTrue(ask_direction.called)
            self.assertTrue(receipt3d.ok, receipt3d.message)
            page3d = workspace.get_page(receipt3d.page_id)
            self.assertEqual(page3d.page_kind, "builtin:second_derivative")
            self.assertEqual(page3d.provenance["params"]["derivative_axis"], direction)
            snapshot3d = provider3d.compute_render_model(page3d, data, _Cancel())
            self.assertEqual(snapshot3d.kind, DataKind.VOLUME_3D)
            self.assertEqual(snapshot3d.array.shape, curve_fixture["data"].shape[:3])
            np.testing.assert_allclose(snapshot3d.array, 2.0, atol=2e-3)
            self.assertEqual([axis.role for axis in snapshot3d.axes[:3]], ["X", "Y", "E"])
            np.testing.assert_allclose(snapshot3d.axes[0].values, curve_fixture["kx"])
            np.testing.assert_allclose(snapshot3d.axes[1].values, curve_fixture["ky"])
            np.testing.assert_allclose(snapshot3d.axes[2].values, curve_fixture["E"])
            exported3d = provider3d.export_payload(page3d, "npz", data)
            with np.load(io.BytesIO(exported3d.data)) as archive:
                np.testing.assert_allclose(archive["sample"], 2.0, atol=2e-3)
                self.assertEqual(archive["derivative_axis"].tolist(), [direction])
        # 用切片插件创建包含 E 轴的二维页
        result = shell.execute_command(
            "builtin.slicing:slice_three_directions", source_page_id=home.page_id
        )
        self.assertTrue(result.ok, result)
        receipts = list(result.result or ())
        self.assertEqual(len(receipts), 3)
        target = None
        for receipt in receipts:
            page = workspace.get_page(receipt.page_id)
            if int(page.provenance["params"].get("axis_index", -1)) in (0, 1):
                target = page
                break
        self.assertIsNotNone(target)
        receipt = self.plugin.runtime.create_second_derivative(
            target.page_id, threshold=0.0, open_view=False, activate=False
        )
        self.assertTrue(receipt.ok, receipt.message)
        page = workspace.get_page(receipt.page_id)
        self.assertEqual(page.page_kind, "builtin:second_derivative")
        provider = self.plugin.provider("builtin:second_derivative")
        snapshot = provider.compute_render_model(page, data, _Cancel())
        self.assertEqual(snapshot.kind, DataKind.MAP_2D)
        # 期望值：由同一来源页二维快照按纯算法计算
        slicing_plugin = self.runtime.active_instance("builtin.slicing").plugin
        source_snapshot = slicing_plugin.axis_provider.compute_render_model(
            target, data, _Cancel()
        )
        data_xy = np.asarray(source_snapshot.array, dtype=np.float64).T
        axes_roles = [str(axis.role) for axis in source_snapshot.axes]
        # 数值 oracle：旧共享纯库 CpuComputeBackend.second_derivative
        if axes_roles[0] in ("X", "Y"):
            energy_axis = fixture["E"]
            expected_xy = CpuComputeBackend.second_derivative(
                data_xy, 1, coordinates=energy_axis, threshold=0.0
            )
            np.testing.assert_allclose(snapshot.array, expected_xy.T, atol=2e-3)
            np.testing.assert_allclose(snapshot.axes[1].values, energy_axis)
            self.assertEqual(snapshot.axes[1].label, "E")
            self.assertEqual(snapshot.axes[1].unit, "eV")
        else:
            momentum_axis = fixture["E"]
            expected_xy = CpuComputeBackend.second_derivative(
                data_xy, 0, coordinates=momentum_axis, threshold=0.0
            )
            np.testing.assert_allclose(snapshot.array, expected_xy.T, atol=2e-3)
        # 阈值口径：低于阈值的曲率置零；页内修改阈值必须经 update_page_params 写回
        high_receipt = self.plugin.runtime.create_second_derivative(
            target.page_id, threshold=1e9, open_view=False, activate=False
        )
        self.assertTrue(high_receipt.ok, high_receipt.message)
        high_page = workspace.get_page(high_receipt.page_id)
        clamped = provider.compute_render_model(high_page, data, _Cancel())
        np.testing.assert_allclose(clamped.array, 0.0)
        updated_receipt = shell.execute_command(
            "builtin.spectral_analysis:set_second_derivative_threshold",
            page_id=page.page_id,
            threshold=1e9,
        )
        self.assertTrue(updated_receipt.ok, updated_receipt.message)
        self.assertTrue(getattr(updated_receipt.result, "ok", False), updated_receipt.result)
        updated_page = workspace.get_page(page.page_id)
        self.assertEqual(float(updated_page.provenance["params"]["threshold"]), 1e9)
        self.assertEqual(
            float(updated_page.provenance["params"]["second_derivative_params"]["threshold"]),
            1e9,
        )
        clamped_updated = provider.compute_render_model(updated_page, data, _Cancel())
        np.testing.assert_allclose(clamped_updated.array, 0.0)
        exported = provider.export_payload(page, "npz", data)
        with np.load(io.BytesIO(exported.data)) as archive:
            self.assertIn("sample", archive.files)
            self.assertIn("threshold", archive.files)
            self.assertEqual(archive["derivative_axis"].tolist(), ["E"])
        for fmt in ("png", "pdf", "svg"):
            self.assertIn(fmt, provider.export_formats)
        png = provider.export_payload(high_page, "png", data)
        rgba = decode_png_rgba(png.data)
        self.assertEqual(rgba.shape[2], 4)

    # ------------------------------------------------------------------ 通用二维页：裁剪链/显示态/局部增强
    def test_generic_map_consumes_crop_chain_display_state_and_enhancement(self):
        workspace, data, _canvas, _shell = self.boot()
        x = np.array([0.0, 1.0, 2.0])
        y = np.array([0.0, 1.0, 2.0, 3.0])
        values = np.arange(12, dtype=np.float64).reshape(3, 4)
        params = {
            "map": {
                "x": x.tolist(),
                "y": y.tolist(),
                "data": values.tolist(),
                "xlabel": "kx",
                "ylabel": "ky",
                "value_label": "Intensity",
                "value_unit": "a.u.",
                "x_unit": "Å⁻¹",
                "y_unit": "Å⁻¹",
            }
        }
        receipt = workspace.create_page(
            "builtin:generic_map2d", params=params, title="通用二维", open_view=False
        )
        self.assertTrue(receipt.ok, receipt.message)
        page = workspace.get_page(receipt.page_id)
        provider = self.plugin.provider("builtin:generic_map2d")
        baseline = provider.compute_render_model(page, data, _Cancel())
        np.testing.assert_allclose(baseline.array, values.T)
        self.assertEqual(baseline.metadata["xlabel"], "kx")
        style = new_display_style(
            levels=(5.0, 45.0, 95.0), opacity_points=[[0.0, 0.0], [1.0, 1.0]]
        )
        style["opacity"]["interpolation"] = "linear"
        region = CropSelection(
            "2d",
            ("X", "Y"),
            (0.0, 1.0, 0.0, 2.0),
        )
        enhancement_region = {
            "region_id": "r1",
            "name": "R1",
            "label": "R1",
            "view": "2d",
            "axes": ("X", "Y"),
            "bounds": (0.0, 1.0, 0.0, 2.0),
            "enabled": True,
            "style": style,
            "projection_visible": True,
        }
        updated = workspace.update_page_params(
            receipt.page_id,
            {
                "crop_regions": [region.to_dict()],
                "display_style": style,
                "colormap": "plasma",
                "local_enhancement": {
                    "background": style,
                    "regions": [enhancement_region],
                    "revision": 1,
                    "common": False,
                },
            },
        )
        self.assertTrue(updated.ok, updated.message)
        page = workspace.get_page(receipt.page_id)
        snapshot = provider.compute_render_model(page, data, _Cancel())
        cropped = values[0:2, 0:3]
        np.testing.assert_allclose(snapshot.array, cropped.T)
        np.testing.assert_allclose(snapshot.axes[0].values, x[:2])
        np.testing.assert_allclose(snapshot.axes[1].values, y[:3])
        self.assertEqual(snapshot.metadata["colormap"], "plasma")
        self.assertEqual(snapshot.metadata["display_style"]["levels"], (5.0, 45.0, 95.0))
        fields = snapshot.metadata["enhancement"]
        self.assertTrue(fields["active"])
        self.assertEqual(tuple(fields["color"].shape), tuple(snapshot.array.shape))
        self.assertEqual(tuple(fields["alpha"].shape), tuple(snapshot.array.shape))
        # 裁空：裁剪框落在数据范围之外 -> 明确报错
        empty_region = CropSelection("2d", ("X", "Y"), (99.0, 100.0, 99.0, 100.0))
        workspace.update_page_params(
            receipt.page_id, {"crop_regions": [empty_region.to_dict()]}
        )
        page = workspace.get_page(receipt.page_id)
        with self.assertRaises(ValueError):
            provider.compute_render_model(page, data, _Cancel())

    # ------------------------------------------------------------------ 对数 / 复制粘贴 / 比较
    def test_log_curve_clipboard_paste_and_kind_checks(self):
        workspace, data, _canvas, shell = self.boot()
        fixture, source_id = self.load_source(data)
        home, view_id = self.open_home(workspace, source_id)
        selection = box3d_from_indices(fixture, (0, 3), (0, 2), (0, 4))
        self.set_selections(self.runtime, shell, view_id, [selection])
        edc_receipt = self.plugin.runtime.create_edc(
            home.page_id, open_view=False, activate=False
        )
        self.assertTrue(edc_receipt.ok, edc_receipt.message)
        edc_page = workspace.get_page(edc_receipt.page_id)
        copied = self.plugin.runtime.copy_curve(edc_page.page_id)
        self.assertTrue(copied["ok"], copied)
        paste_receipt = self.plugin.runtime.paste_curve(
            edc_page.page_id, open_view=False, activate=False
        )
        self.assertTrue(paste_receipt.ok, paste_receipt.message)
        comp_page = workspace.get_page(paste_receipt.page_id)
        self.assertEqual(comp_page.page_kind, "builtin:curve_comparison_1d")
        provider = self.plugin.provider("builtin:curve_comparison_1d")
        context = provider.compute_context(comp_page, data, _Cancel())
        self.assertEqual(context["view"], "1d_comparison")
        self.assertEqual(len(context["curves"]), 2)
        np.testing.assert_allclose(context["curves"][0]["x_data"], context["curves"][1]["x_data"])
        self.assertNotEqual(
            context["curves"][0]["curve_id"], context["curves"][1]["curve_id"]
        )
        # 对数曲线
        log_receipt = self.plugin.runtime.apply_log_curve(
            edc_page.page_id, open_view=False, activate=False
        )
        self.assertTrue(log_receipt.ok, log_receipt.message)
        log_page = workspace.get_page(log_receipt.page_id)
        self.assertEqual(log_page.page_kind, "builtin:log_curve")
        log_provider = self.plugin.provider("builtin:log_curve")
        log_context = log_provider.compute_context(log_page, data, _Cancel())
        self.assertEqual(log_context["view"], "1d")
        self.assertEqual(log_context["ylabel"], "log10(Intensity) (a.u.)")
        nx, ny, ne = fixture["data"].shape[:3]
        _raw_x, raw_y = legacy_profile_oracle(
            fixture, {"X": (0, nx - 1), "Y": (0, ny - 1), "E": (0, ne - 1)}
        )
        expected_log = np.where(raw_y > 0, np.log10(np.where(raw_y > 0, raw_y, 1.0)), np.nan)
        np.testing.assert_allclose(log_context["y_data"], expected_log)
        log_export = log_provider.export_payload(log_page, "npz", data)
        with np.load(io.BytesIO(log_export.data)) as archive:
            np.testing.assert_allclose(archive["intensity"], expected_log)
        # 无正值数据拒绝取对数
        negative_params = {
            "base_curve": {
                "curve_kind": "builtin:generic_curve",
                "title": "neg",
                "source_title": "neg",
                "label": "neg",
                "xlabel": "x",
                "x_data": [0.0, 1.0, 2.0],
                "y_data": [-1.0, -2.0, -3.0],
            }
        }
        neg_receipt = workspace.create_page(
            "builtin:generic_curve", params=negative_params, title="负数曲线", open_view=False
        )
        self.assertTrue(neg_receipt.ok, neg_receipt.message)
        neg_log = self.plugin.runtime.apply_log_curve(
            neg_receipt.page_id, open_view=False, activate=False
        )
        self.assertFalse(neg_log.ok)
        self.assertEqual(neg_log.code, ErrorCode.INVALID_PARAMS.value)
        # 类型不匹配的粘贴被拒绝
        slice_receipt = self.plugin.runtime.create_slice_dos(
            home.page_id, open_view=False, activate=False
        )
        self.assertTrue(slice_receipt.ok, slice_receipt.message)
        slice_page = workspace.get_page(slice_receipt.page_id)
        self.plugin.runtime.copy_curve(slice_page.page_id)
        mismatch = self.plugin.runtime.paste_curve(
            edc_page.page_id, open_view=False, activate=False
        )
        self.assertFalse(mismatch.ok)
        self.assertEqual(mismatch.code, ErrorCode.INVALID_PARAMS.value)

    # ------------------------------------------------------------------ 通用曲线页
    def test_generic_curve_and_curves_pages_and_exports(self):
        workspace, data, _canvas, _shell = self.boot()
        curve_params = {
            "base_curve": {
                "curve_kind": "builtin:generic_curve",
                "curve_id": "main",
                "title": "外部结果",
                "source_title": "来源",
                "label": "拟合",
                "xlabel": "E (eV)",
                "x_axis_key": "E",
                "x_data": [-1.0, 0.0, 1.0],
                "y_data": [1.0, 2.0, 3.0],
            }
        }
        receipt = workspace.create_page(
            "builtin:generic_curve", params=curve_params, title="通用曲线", open_view=False
        )
        self.assertTrue(receipt.ok, receipt.message)
        page = workspace.get_page(receipt.page_id)
        provider = self.plugin.provider("builtin:generic_curve")
        snapshot = provider.compute_render_model(page, data, _Cancel())
        np.testing.assert_allclose(snapshot.axes[0].values, [-1.0, 0.0, 1.0])
        np.testing.assert_allclose(snapshot.array, [1.0, 2.0, 3.0])
        exported = provider.export_payload(page, "npz", data)
        with np.load(io.BytesIO(exported.data)) as archive:
            np.testing.assert_allclose(archive["intensity"], [1.0, 2.0, 3.0])
        # 非法快照在创建初始化时拒绝
        bad = workspace.create_page(
            "builtin:generic_curve",
            params={"base_curve": {"x_data": [1, 2], "y_data": [1]}},
            title="坏曲线",
            open_view=False,
        )
        self.assertFalse(bad.ok)
        # 曲线组
        curves_params = {
            "curves": {
                "xlabel": "E (eV)",
                "ylabel": "Intensity (a.u.)",
                "series": [
                    {"label": "A", "x_data": [0.0, 1.0, 2.0], "y_data": [1.0, 2.0, 3.0]},
                    {"label": "B", "x_data": [0.0, 1.0, 2.0], "y_data": [2.0, 4.0, 6.0]},
                ],
            }
        }
        receipt2 = workspace.create_page(
            "builtin:generic_curves", params=curves_params, title="曲线组", open_view=False
        )
        self.assertTrue(receipt2.ok, receipt2.message)
        page2 = workspace.get_page(receipt2.page_id)
        provider2 = self.plugin.provider("builtin:generic_curves")
        context = provider2.compute_context(page2, data, _Cancel())
        self.assertEqual(context["view"], "1d_comparison")
        self.assertEqual([c["label"] for c in context["curves"]], ["A", "B"])
        exported2 = provider2.export_payload(page2, "npz", data)
        with np.load(io.BytesIO(exported2.data)) as archive:
            self.assertEqual(tuple(archive["curves"].shape), (2, 3))
            self.assertEqual(archive["curve_labels"].tolist(), ["A", "B"])
        # 通用二维导出
        map_receipt = workspace.create_page(
            "builtin:generic_map2d",
            params={
                "map": {
                    "x": [0.0, 1.0],
                    "y": [0.0, 1.0, 2.0],
                    "data": [[1.0, 2.0, 3.0], [4.0, 5.0, 6.0]],
                    "xlabel": "kx",
                    "ylabel": "ky",
                    "value_label": "Intensity",
                    "value_unit": "a.u.",
                    "x_unit": "Å⁻¹",
                    "y_unit": "Å⁻¹",
                }
            },
            title="二维结果",
            open_view=False,
        )
        self.assertTrue(map_receipt.ok, map_receipt.message)
        map_page = workspace.get_page(map_receipt.page_id)
        map_provider = self.plugin.provider("builtin:generic_map2d")
        exported_map = map_provider.export_payload(map_page, "npz", data)
        with np.load(io.BytesIO(exported_map.data)) as archive:
            np.testing.assert_allclose(archive["intensity"], [[1.0, 2.0, 3.0], [4.0, 5.0, 6.0]])

    # ------------------------------------------------------------------ 自定义控件页与 Agent 工具
    def test_custom_widget_controller_and_agent_tool_handlers(self):
        workspace, data, _canvas, _shell = self.boot()
        fixture, source_id = self.load_source(data)
        home = self.make_home(workspace, source_id)
        tools = {
            getattr(item, "tool_id", ""): item
            for item in self.ctx.contributions(EXT_AGENT_TOOLS)
            if str(getattr(item, "tool_id", "")).startswith("builtin.spectral_analysis:")
        }
        result = tools["builtin.spectral_analysis:create_energy_dos"].handler(
            {"page_id": home.page_id}
        )
        self.assertTrue(result.get("ok"), result)
        page = workspace.get_page(result.get("page_id"))
        self.assertEqual(page.page_kind, "builtin:energy_dos")
        copy_result = tools["builtin.spectral_analysis:copy_curve"].handler(
            {"page_id": page.page_id}
        )
        self.assertTrue(copy_result.get("ok"), copy_result)
        log_receipt = self.plugin.runtime.apply_log_curve(
            page.page_id, open_view=False, activate=False
        )
        self.assertTrue(log_receipt.ok, log_receipt.message)
        log_page = workspace.get_page(log_receipt.page_id)
        provider = self.plugin.provider("builtin:log_curve")
        controller = provider.create_view_controller("view-test", log_page, None, self.ctx)
        self.assertIsNotNone(controller.widget())
        controller.on_page_updated(log_page)
        state = controller.export_view_state()
        self.assertEqual(state["schema_version"], 1)
        controller.dispose()
        self.assertIsNone(controller.widget())
        # 序列化往返
        serialized = provider.serialize_page(log_page)
        restored = provider.deserialize_page(serialized, 1)
        self.assertEqual(restored, serialized)
        # 出版图格式可导出；真正不支持的格式明确拒绝
        for fmt in ("png", "pdf", "svg"):
            self.assertIn(fmt, provider.export_formats)
        log_png = provider.export_payload(log_page, "png", data)
        self.assertEqual(decode_png_rgba(log_png.data).shape[2], 4)
        with self.assertRaises(ContractError) as caught:
            provider.export_payload(log_page, "xyz", data)
        self.assertEqual(caught.exception.code, ErrorCode.UNSUPPORTED_FORMAT)

    # ------------------------------------------------------------------ 出版图与命令重注册
    def test_publication_figures_match_shared_renderers_pixels_and_tables(self):
        from bandscope.exporting.plugin_result_figures import (
            render_curve_group_figure,
            render_map_figure,
        )
        from bandscope.exporting.publication_models import (
            DEFAULT_STYLE_ID,
            OutputOptions,
            PublicationSnapshot,
            resolve_style,
        )
        from bandscope.exporting.publication_renderers import render_snapshot

        workspace, data, _canvas, _shell = self.boot()
        # 1D 单曲线（generic_curve）：PNG 像素与共享 publication_renderers 渲染一致
        curve_params = {
            "base_curve": {
                "curve_kind": "builtin:generic_curve",
                "curve_id": "main",
                "title": "通用曲线",
                "source_title": "来源",
                "label": "拟合",
                "xlabel": "E (eV)",
                "x_axis_key": "E",
                "x_data": [-1.0, 0.0, 1.0],
                "y_data": [1.0, 2.0, 3.0],
            }
        }
        receipt = workspace.create_page(
            "builtin:generic_curve", params=curve_params, title="通用曲线", open_view=False
        )
        self.assertTrue(receipt.ok, receipt.message)
        page = workspace.get_page(receipt.page_id)
        provider = self.plugin.provider("builtin:generic_curve")
        for fmt in ("png", "pdf", "svg"):
            self.assertIn(fmt, provider.export_formats)
        png_payload = provider.export_payload(page, "png", data)
        decoded = decode_png_rgba(png_payload.data)
        options = OutputOptions().with_updates(fmt="png")
        expected_w, expected_h = options.target_pixels("1d")
        self.assertEqual(decoded.shape[:2], (expected_h, expected_w))
        self.assertGreater(int(np.count_nonzero(decoded[:, :, :3] < 250)), 100)
        snapshot = PublicationSnapshot(
            snapshot_id="ref",
            source_page_id=page.page_id,
            source_page_title="通用曲线",
            page_kind="builtin:generic_curve",
            view="1d",
            view_family="1d",
            captured_at="2026-01-01T00:00:00",
            cmap_name="magma",
            levels_params=(10.0, 50.0, 90.0),
            locked_range=None,
        )
        snapshot.payload = {
            "curve": {
                "x": np.array([-1.0, 0.0, 1.0]),
                "y": np.array([1.0, 2.0, 3.0]),
                "label": "拟合",
                "curve_id": "main",
                "source_title": "来源",
                "is_base": True,
                "palette_slot": 0,
            },
            "title": "通用曲线",
            "xlabel": "E (eV)",
            "ylabel": "Intensity (a.u.)",
            "flip_axis": None,
        }
        reference_figure = render_snapshot(
            snapshot,
            resolve_style("1d", DEFAULT_STYLE_ID["1d"]),
            {},
            options,
        )
        try:
            reference_png = png_from_figure(reference_figure)
        finally:
            reference_figure.clear()
        np.testing.assert_array_equal(decoded, decode_png_rgba(reference_png))
        pdf_payload = provider.export_payload(page, "pdf", data)
        self.assertTrue(pdf_payload.data.startswith(b"%PDF"))
        svg_payload = provider.export_payload(page, "svg", data)
        self.assertIn(b"<svg", svg_payload.data[:500])

        # 1D 曲线组（generic_curves）：PNG 像素与共享曲线组渲染一致
        curves_params = {
            "curves": {
                "xlabel": "E (eV)",
                "ylabel": "Intensity (a.u.)",
                "series": [
                    {"label": "A", "x_data": [0.0, 1.0, 2.0], "y_data": [1.0, 2.0, 3.0]},
                    {"label": "B", "x_data": [0.0, 1.0, 2.0], "y_data": [2.0, 4.0, 6.0]},
                ],
            }
        }
        group_receipt = workspace.create_page(
            "builtin:generic_curves", params=curves_params, title="曲线组", open_view=False
        )
        self.assertTrue(group_receipt.ok, group_receipt.message)
        group_page = workspace.get_page(group_receipt.page_id)
        group_provider = self.plugin.provider("builtin:generic_curves")
        for fmt in ("png", "pdf", "svg"):
            self.assertIn(fmt, group_provider.export_formats)
        group_png = group_provider.export_payload(group_page, "png", data)
        group_decoded = decode_png_rgba(group_png.data)
        group_figure = render_curve_group_figure(
            {
                "title": "曲线组",
                "xlabel": "E (eV)",
                "ylabel": "Intensity (a.u.)",
                "x": np.array([0.0, 1.0, 2.0]),
                "curves": [
                    {"label": "A", "y": np.array([1.0, 2.0, 3.0])},
                    {"label": "B", "y": np.array([2.0, 4.0, 6.0])},
                ],
            },
            options,
        )
        try:
            group_reference_png = png_from_figure(group_figure)
        finally:
            group_figure.clear()
        np.testing.assert_array_equal(group_decoded, decode_png_rgba(group_reference_png))
        with np.load(io.BytesIO(group_provider.export_payload(group_page, "npz", data).data)) as archive:
            np.testing.assert_allclose(
                archive["curves"], [[1.0, 2.0, 3.0], [2.0, 4.0, 6.0]]
            )

        # 2D 通用结果页（generic_map2d）：PNG 像素与共享二维渲染一致，NaN 画成缺失灰
        map_data = [[1.0, 2.0], [3.0, 4.0], [5.0, float("nan")]]
        map_params = {
            "map": {
                "x": [0.0, 1.0, 2.0],
                "y": [0.0, 1.0],
                "data": map_data,
                "xlabel": "kx",
                "ylabel": "ky",
                "value_label": "Intensity",
                "value_unit": "a.u.",
                "x_unit": "Å⁻¹",
                "y_unit": "Å⁻¹",
            }
        }
        map_receipt = workspace.create_page(
            "builtin:generic_map2d", params=map_params, title="二维结果", open_view=False
        )
        self.assertTrue(map_receipt.ok, map_receipt.message)
        map_page = workspace.get_page(map_receipt.page_id)
        map_provider = self.plugin.provider("builtin:generic_map2d")
        for fmt in ("png", "pdf", "svg"):
            self.assertIn(fmt, map_provider.export_formats)
        map_png = map_provider.export_payload(map_page, "png", data)
        map_decoded = decode_png_rgba(map_png.data)
        map_w, map_h = options.target_pixels("2d")
        self.assertEqual(map_decoded.shape[1], map_w)
        self.assertAlmostEqual(map_decoded.shape[0], map_h, delta=1)
        self.assertTrue(
            np.any(np.all(map_decoded[:, :, :3] == np.array([217, 217, 217]), axis=2))
        )
        map_figure = render_map_figure(
            {
                "x": np.array([0.0, 1.0, 2.0]),
                "y": np.array([0.0, 1.0]),
                "data": np.array(map_data, dtype=np.float64),
                "xlabel": "kx",
                "ylabel": "ky",
                "colorbar_label": "Intensity（a.u.）",
            },
            options,
        )
        try:
            map_reference_png = png_from_figure(map_figure)
        finally:
            map_figure.clear()
        np.testing.assert_array_equal(map_decoded, decode_png_rgba(map_reference_png))
        map_pdf = map_provider.export_payload(map_page, "pdf", data)
        self.assertTrue(map_pdf.data.startswith(b"%PDF"))
        with np.load(io.BytesIO(map_provider.export_payload(map_page, "npz", data).data)) as archive:
            np.testing.assert_allclose(
                archive["intensity"], np.array(map_data, dtype=np.float64), equal_nan=True
            )

    def test_commands_survive_hot_reload_and_unsupported_format_rejection(self):
        workspace, data, _canvas, shell = self.boot()
        # 注册表包含新增的页内阈值写回命令
        probe = shell.execute_command(
            "builtin.spectral_analysis:set_second_derivative_threshold",
            page_id="missing-page",
            threshold=0.0,
        )
        self.assertNotEqual(probe.code, "unknown_command")
        # 热重载后内核事件触发命令重注册（Disposable 已释放，同名命令仍可用）
        reload_receipt = self.runtime.reload_plugin("builtin.spectral_analysis")
        self.assertTrue(
            getattr(reload_receipt, "ok", False),
            reload_receipt.to_dict() if hasattr(reload_receipt, "to_dict") else reload_receipt,
        )
        process_events(self.app, rounds=2)
        after_reload = shell.execute_command(
            "builtin.spectral_analysis:create_energy_dos", page_id=None
        )
        self.assertNotEqual(after_reload.code, "unknown_command")
        # 已支持页型对未声明格式仍报 unsupported_format（零静默降级）
        instance = self.runtime.active_instance("builtin.spectral_analysis")
        self.assertIsNotNone(instance)
        provider = instance.plugin.provider("builtin:generic_map2d")
        with self.assertRaises(ContractError) as caught:
            provider.export_payload(None, "figure", data)
        self.assertEqual(caught.exception.code, ErrorCode.UNSUPPORTED_FORMAT)
        # 停用后命令释放
        self.assertTrue(self.runtime.deactivate_plugin("builtin.spectral_analysis"))
        process_events(self.app, rounds=2)
        gone = shell.execute_command(
            "builtin.spectral_analysis:create_energy_dos", page_id=None
        )
        self.assertFalse(gone.ok)
        self.assertEqual(gone.code, "unknown_command")

    # ------------------------------------------------------------------ 迁自 1.x：通用结果快照校验（纯函数）
    def test_generic_result_normalizers_and_contexts_match_legacy_contract(self):
        x_values = np.linspace(-1.0, 1.0, 7)
        original = np.cos(2.0 * x_values)
        fit = 0.8 * original + 0.1
        residual = original - fit
        residual[3] = np.nan
        curves_params = {
            "curves": {
                "xlabel": "Energy (eV)",
                "ylabel": "强度（counts）",
                "series": [
                    {"label": "原曲线", "x_data": x_values.tolist(), "y_data": original.tolist()},
                    {"label": "拟合曲线", "x_data": x_values.tolist(), "y_data": fit.tolist()},
                    {"label": "残差", "x_data": x_values.tolist(), "y_data": residual.tolist()},
                ],
            }
        }
        curves = normalize_curves(curves_params)
        self.assertIsNotNone(curves)
        self.assertEqual(curves["curve_count"], 3)
        self.assertEqual(curves["point_count"], x_values.size)
        context = curves_context("曲线组", curves)
        self.assertEqual(context["view"], "1d_comparison")
        self.assertEqual(context["xlabel"], "Energy (eV)")
        self.assertEqual(context["ylabel"], "强度（counts）")
        self.assertEqual([item["label"] for item in context["curves"]], ["原曲线", "拟合曲线", "残差"])
        for item, expected in zip(context["curves"], (original, fit, residual)):
            np.testing.assert_array_equal(item["x_data"], x_values)
            np.testing.assert_allclose(item["y_data"], expected, equal_nan=True)
        # 降序坐标合法
        descending = normalize_curves(
            {
                "curves": {
                    "xlabel": "E (eV)",
                    "ylabel": "I",
                    "series": [
                        {
                            "label": "原曲线",
                            "x_data": x_values[::-1].tolist(),
                            "y_data": original[::-1].tolist(),
                        }
                    ],
                }
            }
        )
        self.assertIsNotNone(descending)

        def curves_with(**overrides):
            params = {
                "curves": {
                    "xlabel": "Energy (eV)",
                    "ylabel": "强度（counts）",
                    "series": [dict(item) for item in curves_params["curves"]["series"]],
                }
            }
            params["curves"].update(overrides)
            return params

        bad_series = curves_with()
        bad_series["curves"]["series"][1]["y_data"] = bad_series["curves"]["series"][1]["y_data"][:-1]
        other_axis = curves_with()
        other_axis["curves"]["series"][2]["x_data"] = (x_values + 0.5).tolist()
        non_monotonic = curves_with(
            series=[{"label": "乱序", "x_data": [0.0, 1.0, 1.0, 2.0], "y_data": [1.0, 2.0, 3.0, 4.0]}]
        )
        non_finite = curves_with(
            series=[{"label": "非有限", "x_data": [0.0, float("inf"), 2.0], "y_data": [1.0, 2.0, 3.0]}]
        )
        wrong_type = {"curves": "not-a-mapping"}
        empty = curves_with(series=[])
        for params in (bad_series, other_axis, non_monotonic, non_finite, wrong_type, empty):
            self.assertIsNone(normalize_curves(params))

        map_x = np.array([-0.6, -0.1, 0.4])
        map_y = np.array([2.0, 1.0, 0.0, -1.0])
        map_data = np.array(
            [
                [1.0, 2.0, 3.0, 4.0],
                [5.0, np.nan, 7.0, 8.0],
                [9.0, 10.0, 11.0, 12.0],
            ]
        )

        def map_params():
            return {
                "map": {
                    "x": map_x.tolist(),
                    "y": map_y.tolist(),
                    "data": map_data.tolist(),
                    "xlabel": "动量 k (1/Å)",
                    "ylabel": "能量 E (eV)",
                    "value_label": "扣背景强度",
                    "value_unit": "counts",
                    "x_unit": "1/Å",
                    "y_unit": "eV",
                }
            }

        mapped = normalize_map(map_params())
        self.assertIsNotNone(mapped)
        self.assertEqual(mapped["point_count"], [len(map_x), len(map_y)])
        self.assertEqual(mapped["value_label"], "扣背景强度")
        self.assertEqual(value_label_text(mapped), "扣背景强度（counts）")
        map_ctx = map_context("二维图", mapped)
        self.assertEqual(map_ctx["view"], "2d")
        np.testing.assert_array_equal(map_ctx["x"], map_x)
        np.testing.assert_array_equal(map_ctx["y"], map_y)
        np.testing.assert_allclose(map_ctx["data"], map_data, equal_nan=True)
        self.assertEqual(map_ctx["value_label"], "扣背景强度")
        self.assertEqual(map_ctx["value_unit"], "counts")
        self.assertEqual(map_ctx["x_unit"], "1/Å")
        self.assertEqual(map_ctx["y_unit"], "eV")
        # NaN 是声明过的缺失点，不是零
        self.assertTrue(np.isnan(map_ctx["data"][1, 1]))
        self.assertTrue(np.isnan(context["curves"][2]["y_data"][3]))

        bad_shape = map_params()
        bad_shape["map"]["data"] = bad_shape["map"]["data"][:-1]
        bad_length = map_params()
        bad_length["map"]["y"] = bad_length["map"]["y"][:-1]
        bad_units = map_params()
        bad_units["map"]["x_unit"] = 3.0
        missing_value = map_params()
        missing_value["map"]["value_label"] = ""
        bad_points = map_params()
        bad_points["map"]["x"] = [0.0, 1.0, float("nan")]
        for params in (bad_shape, bad_length, bad_units, missing_value, bad_points):
            self.assertIsNone(normalize_map(params))




if __name__ == "__main__":
    unittest.main()
