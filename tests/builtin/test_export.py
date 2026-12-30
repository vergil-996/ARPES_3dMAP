# -*- coding: utf-8 -*-
"""R8-PersistenceExport 导出测试：ext.exporters、格式分派、零静默降级与数值一致。"""
from __future__ import annotations

import copy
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
from PyQt5.QtCore import QCoreApplication, QEvent, Qt
from PyQt5.QtWidgets import QApplication, QWidget

from bandscope.contracts.data import AxisSpec, DataKind, DataScope, DataSnapshot
from bandscope.contracts.errors import ErrorCode
from bandscope.contracts.persistence import ExportPayload, ExportReceipt
from bandscope.contracts.plugin import BandScopePlugin, PluginOrigin
from bandscope.contracts.services import (
    CORE_EXPORT,
    CORE_PERSISTENCE,
    CORE_SHELL,
    CORE_WORKSPACE,
    EXT_EXPORTERS,
    EXT_PAGE_TYPES,
)
from bandscope.builtin.export import blender as blender_support
from bandscope.builtin.export.direct import (
    MapExportRequest,
    Result1DExportRequest,
    export_1d_result,
    export_map_result,
)
from bandscope.builtin.export.exporters import PublicationExporter, TabularExporter, snapshot_to_export_dict
from bandscope.builtin.export.blender_export import BlenderExportJob
from bandscope.exporting.blender_project import load_blender_project
from bandscope.kernel.lifecycle import KernelRuntime
from tests.builtin.test_persistence_support import prepare_runtime_data_root
from tests.support.blender import project_report_boxes, project_report_texts, project_report_volume


def ensure_app() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication(sys.argv[:1])
    return app


def process_events(app: QApplication, rounds: int = 3) -> None:
    for _ in range(rounds):
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        app.processEvents()


def _legacy_view_recipe(source_id: str, sha: str, *, params=None, page_kind: str = "home",
                        page_id: str = "home", title: str = "原始视图",
                        shape=(4, 3, 5, 4)):
    from bandscope.core.view_recipe import FORMAT, digest, plain, state_digest

    page_params = copy.deepcopy(params or {
        "control_state": {"image": {"slider_time": {"value": 0}}},
    })
    node = plain({
        "operation": page_kind, "operation_version": 1, "source_id": source_id,
        "inputs": [], "params": page_params,
    })
    key = digest(node)
    legacy = plain({
        "format": FORMAT, "schema_version": 1, "app_version": "1.0.0",
        "primary_source_id": source_id,
        "sources": {source_id: {
            "source_id": source_id, "sha256": sha, "size": 128, "layout": {},
        }},
        "recipes": {key: node},
        "pages": [{
            "page_id": page_id, "title": title, "page_kind": page_kind,
            "source_page_id": None, "params": copy.deepcopy(page_params), "recipe_id": key,
        }],
        "home_page_id": page_id, "target_page_id": page_id,
        "scopes": {"full": {
            "scope_id": "full", "is_full": True,
            "full_shape": list(shape), "ranges": None, "generation": 0,
        }},
        "environment": {"denoise_methods": [], "denoise_controls": {}},
        "view_state": {}, "publication": {}, "results": {},
    })
    legacy["state_digest"] = state_digest(legacy)
    return legacy


def _axis(role: str, label: str, unit: str, values) -> AxisSpec:
    arr = np.asarray(values, dtype=np.float64)
    diffs = np.diff(arr) if arr.size >= 2 else np.asarray([], dtype=np.float64)
    return AxisSpec(
        role=role,
        label=label,
        unit=unit,
        values=arr,
        is_monotonic=bool(diffs.size == 0 or np.all(diffs > 0) or np.all(diffs < 0)),
        is_uniform=bool(diffs.size == 0 or np.allclose(diffs, diffs[0], rtol=1e-9, atol=1e-12)),
    )


class ProbeExportProvider:
    def __init__(self, page_kind: str, *, kind: str = "2d", formats=None, payload_factory=None,
                 flipped: bool = False):
        self.page_kind = page_kind
        self.display_name = "探针导出页"
        self.requires_source = False
        self.can_duplicate = True
        self.surface_kind = "3d" if kind == "3d" else "custom_widget"
        self.flipped = bool(flipped)
        if formats is None:
            formats = (
                "csv", "txt", "mat", "npz", "png", "pdf", "svg",
                "custom", "blender_project", "calibrated_npz",
            )
        self.export_formats = tuple(formats)
        self.owner_plugin_id = "probe.export_owner"
        self.kind = kind
        self.last_snapshot = None
        self.payload_factory = payload_factory
        self.payload_calls = []
        self.x = np.array([-1.5, -0.5, 0.5, 1.5], dtype=np.float64)
        self.y = np.array([-2.0, 0.0, 2.0], dtype=np.float64)
        self.data = np.arange(12, dtype=np.float64).reshape(3, 4) * 0.5 + 1.0
        self.curve_y = np.array([1.0, 2.5, 0.5, 4.0], dtype=np.float64)
        x_idx, y_idx, e_idx = np.indices((3, 4, 5))
        self.volume = (0.15 + 0.2 * x_idx + 0.08 * y_idx + 0.06 * e_idx).astype(np.float32)

    def create_initial_params(self, init_args, ctx):
        return copy.deepcopy(dict(init_args.get("params") or {}))

    def compute_render_model(self, page, data, cancel):
        if self.kind == "1d":
            x_axis = _axis("E", "E", "eV", self.x)
            y_axis = _axis("Y", "Intensity", "a.u.", np.arange(self.curve_y.size))
            snapshot = DataSnapshot(
                scope=DataScope.DISPLAYED_CURRENT,
                kind=DataKind.CURVE_1D,
                source_id="probe-source",
                array=self.curve_y,
                axes=(x_axis, y_axis),
                data_generation=1,
                page_id=str(getattr(page, "page_id", "") or ""),
                e_flipped=self.flipped,
                metadata={"title": "探针页", "xlabel": "E (eV)", "ylabel": "Intensity (a.u.)", "x_axis_key": "E"},
            )
        elif self.kind == "3d":
            x_axis = _axis("X", "kx", "Å⁻¹", np.linspace(-1.0, 1.0, 3))
            y_axis = _axis("Y", "ky", "Å⁻¹", np.linspace(-2.0, 2.0, 4))
            e_axis = _axis("E", "E", "eV", np.linspace(1.0, -1.0, 5))
            snapshot = DataSnapshot(
                scope=DataScope.DISPLAYED_CURRENT,
                kind=DataKind.VOLUME_3D,
                source_id="probe-source",
                array=self.volume,
                axes=(x_axis, y_axis, e_axis),
                data_generation=1,
                page_id=str(getattr(page, "page_id", "") or ""),
            )
        else:
            x_axis = _axis("X", "kx", "Å⁻¹", self.x)
            y_axis = _axis("Y", "ky", "Å⁻¹", self.y)
            snapshot = DataSnapshot(
                scope=DataScope.DISPLAYED_CURRENT,
                kind=DataKind.MAP_2D,
                source_id="probe-source",
                array=self.data,
                axes=(x_axis, y_axis),
                data_generation=1,
                page_id=str(getattr(page, "page_id", "") or ""),
                e_flipped=self.flipped,
                metadata={"xlabel": "kx (Å⁻¹)", "ylabel": "ky (Å⁻¹)", "value_label": "探针强度"},
            )
        self.last_snapshot = snapshot
        return snapshot

    def create_view_controller(self, view_id, page, parent_widget, ctx):
        widget = QWidget(parent_widget)
        return SimpleNamespace(
            widget=lambda: widget, dispose=widget.deleteLater,
            export_view_state=lambda: {}, restore_view_state=lambda state: None,
        )

    def serialize_page(self, page):
        provenance = getattr(page, "provenance", {}) or {}
        return copy.deepcopy(dict(provenance.get("params") or {}))

    def deserialize_page(self, payload, schema_version):
        return copy.deepcopy(dict(payload or {}))

    def export_payload(self, page, format_id, data):
        fmt = str(format_id).strip().lower()
        self.payload_calls.append(fmt)
        if callable(self.payload_factory):
            return self.payload_factory(page, fmt, data)
        if fmt == "custom":
            return ExportPayload(
                format_id="custom",
                suggested_filename="probe.custom",
                mime_type="application/x-probe",
                data=b"PROBE-CUSTOM-PAYLOAD",
            )
        if fmt == "png":
            self.last_snapshot = self.compute_render_model(page, data, None)
            return ExportPayload(
                format_id="png", suggested_filename="probe.png",
                mime_type="image/png", data=b"\x89PNG\r\n\x1a\nPROBE",
            )
        if fmt == "pdf":
            self.last_snapshot = self.compute_render_model(page, data, None)
            return ExportPayload(
                format_id="pdf", suggested_filename="probe.pdf",
                mime_type="application/pdf", data=b"%PDF-1.4\nPROBE",
            )
        if fmt == "svg":
            self.last_snapshot = self.compute_render_model(page, data, None)
            return ExportPayload(
                format_id="svg", suggested_filename="probe.svg",
                mime_type="image/svg+xml",
                data=b'<svg xmlns="http://www.w3.org/2000/svg"></svg>',
            )
        raise NotImplementedError("标准表格/工程格式交给 ext.exporters 通用导出器")


class ProbeExportPlugin(BandScopePlugin):
    def __init__(self, page_kind: str, *, kind: str = "2d", formats=None, payload_factory=None,
                 flipped: bool = False):
        self.page_kind = page_kind
        self.kind = kind
        self.formats = formats
        self.payload_factory = payload_factory
        self.flipped = bool(flipped)
        self.provider = None

    def activate(self, ctx):
        self.provider = ProbeExportProvider(
            self.page_kind,
            kind=self.kind,
            formats=self.formats,
            payload_factory=self.payload_factory,
            flipped=self.flipped,
        )
        ctx.contribute(EXT_PAGE_TYPES, self.provider)

    def deactivate(self):
        self.provider = None


class ExportPluginRuntimeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="bandscope-r8-export-")
        self.tmp_root = Path(self._tmp.name)
        self.runtime = None

    def tearDown(self):
        if self.runtime is not None:
            try:
                self.runtime.shutdown()
            except Exception:
                pass
            self.runtime = None
        process_events(self.app, rounds=4)
        self._tmp.cleanup()

    def _boot(self):
        data_root = prepare_runtime_data_root(self.tmp_root, "data")
        runtime = KernelRuntime(data_root=data_root)
        receipt = runtime.boot()
        self.runtime = runtime
        self.assertTrue(receipt.ok, receipt.to_dict())
        return runtime

    def _activate_probe(
        self, runtime, page_kind: str, *, kind: str = "2d", formats=None,
        payload_factory=None, plugin_id: str = "probe.export_owner", flipped: bool = False,
    ):
        plugin = ProbeExportPlugin(
            page_kind, kind=kind, formats=formats, payload_factory=payload_factory,
            flipped=flipped,
        )
        instance = runtime.activate_plugin_object(
            plugin,
            plugin_id=plugin_id,
            version="2.0.0",
            origin=PluginOrigin.LOCAL_UNSIGNED,
        )
        self.assertTrue(instance.active)
        workspace = runtime.services.lookup(CORE_WORKSPACE)
        created = workspace.create_page(page_kind, params={"marker": 3}, title="探针页")
        self.assertTrue(created.ok, created.message)
        return plugin, created.page_id

    def test_export_page_tabular_and_publication_formats(self):
        runtime = self._boot()
        plugin, page_id = self._activate_probe(runtime, "probe:export_2d")
        export = runtime.services.lookup(CORE_EXPORT)
        provider = plugin.provider
        formats = list(export.list_formats(page_id))
        self.assertIn("csv", formats)
        self.assertIn("png", formats)
        self.assertIn("blender_project", formats)

        # 表格三路数值一致：csv / txt / mat / npz 与同一快照数组逐值一致
        csv_path = self.tmp_root / "grid.csv"
        receipt = export.export_page(page_id, "csv", str(csv_path))
        self.assertTrue(receipt.ok, receipt.message)
        self.assertEqual(receipt.code, ErrorCode.OK.value)
        self.assertEqual(receipt.bytes_written, csv_path.stat().st_size)
        lines = csv_path.read_text(encoding="utf-8").strip().splitlines()
        self.assertEqual(len(lines), provider.data.shape[0] + 1)
        self.assertIn("kx", lines[0])
        self.assertIn("ky", lines[0])
        # 表头：角标 + x 坐标列
        for row_index in range(provider.data.shape[0]):
            cells = lines[row_index + 1].split(",")
            row_values = [float(value) for value in cells[1:]]
            np.testing.assert_allclose(row_values, provider.data[row_index], rtol=1e-6, atol=1e-6)

        txt_path = self.tmp_root / "grid.txt"
        receipt_txt = export.export_page(page_id, "txt", str(txt_path))
        self.assertTrue(receipt_txt.ok, receipt_txt.message)
        self.assertIn("# rows =", txt_path.read_text(encoding="utf-8"))

        npz_path = self.tmp_root / "grid.npz"
        receipt_npz = export.export_page(page_id, "npz", str(npz_path))
        self.assertTrue(receipt_npz.ok, receipt_npz.message)
        with np.load(str(npz_path)) as loaded:
            np.testing.assert_allclose(loaded["intensity"], provider.data, rtol=1e-9, atol=1e-9)
            np.testing.assert_allclose(loaded["kx"], provider.x, rtol=1e-9, atol=1e-9)
            np.testing.assert_allclose(loaded["ky"], provider.y, rtol=1e-9, atol=1e-9)

        mat_path = self.tmp_root / "grid.mat"
        receipt_mat = export.export_page(page_id, "mat", str(mat_path))
        self.assertTrue(receipt_mat.ok, receipt_mat.message)
        from scipy.io import loadmat
        loaded_mat = loadmat(str(mat_path))
        np.testing.assert_allclose(loaded_mat["intensity"], provider.data, rtol=1e-9, atol=1e-9)

        # 出版图三格式
        for fmt, magic in (
            ("png", b"\x89PNG"),
            ("pdf", b"%PDF"),
            ("svg", b"<svg"),
        ):
            target = self.tmp_root / f"figure.{fmt}"
            figure_receipt = export.export_page(page_id, fmt, str(target))
            self.assertTrue(figure_receipt.ok, fmt + ":" + figure_receipt.message)
            data = target.read_bytes()
            self.assertGreater(len(data), 0, fmt)
            if fmt == "svg":
                self.assertTrue(magic.lower() in data.lower(), fmt)
            else:
                self.assertTrue(data.startswith(magic), fmt)

        # 画面/出版图/表格三路数值一致：同一快照的表格字典与出版快照使用相同图像数组
        snapshot = provider.last_snapshot
        self.assertIsNotNone(snapshot)
        export_dict, _primary = snapshot_to_export_dict(snapshot)
        publication_snapshot = PublicationExporter()._snapshot_2d(
            type("P", (), {"page_id": page_id, "title": "探针页", "page_kind": "probe:export_2d"})(),
            snapshot,
        )
        np.testing.assert_allclose(export_dict["intensity"], publication_snapshot.payload["image"], rtol=1e-12, atol=1e-12)
        self.assertEqual(publication_snapshot.payload["extent"][:2], (float(provider.x.min()), float(provider.x.max())))

        # 专用导出载荷：provider.export_payload 返回 ExportPayload
        custom_path = self.tmp_root / "custom.bin"
        custom_receipt = export.export_page(page_id, "custom", str(custom_path))
        self.assertTrue(custom_receipt.ok, custom_receipt.message)
        self.assertEqual(custom_path.read_bytes(), b"PROBE-CUSTOM-PAYLOAD")

        # Blender 工程导出必须是真实 .blend 任务；非 .blend 目标显式拒绝（真实编排见专用测试）
        blender_path = self.tmp_root / "project.json"
        blender_receipt = export.export_page(page_id, "blender_project", str(blender_path))
        self.assertFalse(blender_receipt.ok)
        self.assertEqual(blender_receipt.code, ErrorCode.INVALID_PARAMS.value)
        self.assertFalse(blender_path.exists())

        # 定标导出
        calibrated_path = self.tmp_root / "calibrated.npz"
        calibrated_receipt = export.export_page(page_id, "calibrated_npz", str(calibrated_path))
        self.assertTrue(calibrated_receipt.ok, calibrated_receipt.message)
        with np.load(str(calibrated_path)) as loaded:
            np.testing.assert_allclose(loaded["sample"], provider.data, rtol=1e-9, atol=1e-9)

    def test_export_error_paths_and_1d_curve(self):
        runtime = self._boot()
        plugin, page_id = self._activate_probe(runtime, "probe:export_1d", kind="1d")
        export = runtime.services.lookup(CORE_EXPORT)
        workspace = runtime.services.lookup(CORE_WORKSPACE)

        # 未声明格式零静默降级
        target = self.tmp_root / "nope.csv"
        unsupported = export.export_page(page_id, "xyz_format", str(target))
        self.assertFalse(unsupported.ok)
        self.assertEqual(unsupported.code, ErrorCode.UNSUPPORTED_FORMAT.value)
        self.assertFalse(target.exists())

        # 目标已存在且未 overwrite
        csv_path = self.tmp_root / "curve.csv"
        first = export.export_page(page_id, "csv", str(csv_path))
        self.assertTrue(first.ok, first.message)
        second = export.export_page(page_id, "csv", str(csv_path))
        self.assertFalse(second.ok)
        self.assertEqual(second.code, ErrorCode.FILE_EXISTS.value)
        overwritten = export.export_page(page_id, "csv", str(csv_path), overwrite=True)
        self.assertTrue(overwritten.ok, overwritten.message)
        rows = [line.split(",") for line in csv_path.read_text(encoding="utf-8").strip().splitlines()[1:]]
        np.testing.assert_allclose([float(row[1]) for row in rows], plugin.provider.curve_y, rtol=1e-6, atol=1e-6)
        np.testing.assert_allclose([float(row[0]) for row in rows], plugin.provider.x, rtol=1e-6, atol=1e-6)

        figure_path = self.tmp_root / "curve.png"
        figure = export.export_page(page_id, "png", str(figure_path))
        self.assertTrue(figure.ok, figure.message)
        self.assertTrue(figure_path.read_bytes().startswith(b"\x89PNG"))

        # 页面不存在
        missing = export.export_page("no-such-page", "csv", str(self.tmp_root / "x.csv"))
        self.assertFalse(missing.ok)
        self.assertEqual(missing.code, ErrorCode.PAGE_NOT_FOUND.value)

        # 定向导出包装
        direct_path = self.tmp_root / "direct.csv"
        outcome = export_map_result(
            runtime.active_instance("builtin.export").context,
            MapExportRequest(page_id=page_id, output_path=str(direct_path), kind="data", fmt="csv"),
        )
        self.assertTrue(outcome.ok, outcome.error_message)
        self.assertEqual(outcome.error_code, None)
        self.assertEqual(outcome.page_id, page_id)
        self.assertTrue(direct_path.is_file())

        # 外壳命令 / Agent 工具
        shell = runtime.services.lookup(CORE_SHELL)
        formats_receipt = shell.execute_command("builtin.export:list_formats", page_id=page_id)
        self.assertTrue(formats_receipt.ok, formats_receipt)
        self.assertIn("csv", tuple(formats_receipt.result))
        command_path = self.tmp_root / "via_command.npz"
        export_receipt = shell.execute_command(
            "builtin.export:export_page",
            page_id=page_id,
            format_id="npz",
            target_path=str(command_path),
            overwrite=False,
        )
        self.assertTrue(export_receipt.ok, export_receipt)
        result = export_receipt.result
        self.assertIsInstance(result, ExportReceipt)
        self.assertTrue(result.ok, result.message)
        self.assertTrue(command_path.is_file())
        self.assertEqual(workspace.get_page(page_id).title, "探针页")

    def test_direct_export_figure_uses_provider_payload_and_menu_matches_formats(self):
        runtime = self._boot()
        plugin, page_id = self._activate_probe(runtime, "probe:figure_1d", kind="1d")
        ctx = runtime.active_instance("builtin.export").context
        target = self.tmp_root / "direct-figure.png"
        outcome = export_1d_result(ctx, Result1DExportRequest(
            page_id=page_id, output_path=str(target), kind="figure", fmt="png",
        ))
        self.assertTrue(outcome.ok, outcome.error_message)
        self.assertEqual(outcome.page_kind, "probe:figure_1d")
        self.assertEqual(outcome.fmt, "png")
        self.assertIn("png", plugin.provider.payload_calls)
        self.assertTrue(target.read_bytes().startswith(b"\x89PNG"))

        plugin2, page_id2 = self._activate_probe(
            runtime, "probe:figure_2d", kind="2d", plugin_id="probe.export_owner2",
        )
        target_pdf = self.tmp_root / "direct-map.pdf"
        outcome2 = export_map_result(ctx, MapExportRequest(
            page_id=page_id2, output_path=str(target_pdf), kind="figure", fmt="pdf",
        ))
        self.assertTrue(outcome2.ok, outcome2.error_message)
        self.assertIn("pdf", plugin2.provider.payload_calls)
        self.assertTrue(target_pdf.read_bytes().startswith(b"%PDF"))

        # kind=data 传 figure 格式必须显式拒绝
        bad = export_map_result(ctx, MapExportRequest(
            page_id=page_id2, output_path=str(self.tmp_root / "bad.png"), kind="data", fmt="png",
        ))
        self.assertFalse(bad.ok)
        self.assertEqual(bad.error_code, "unsupported_format")
        self.assertFalse((self.tmp_root / "bad.png").exists())

        # 页型未声明 figure 格式：service 与 direct 均显式 unsupported_format，零静默降级
        plugin3, page_id3 = self._activate_probe(
            runtime, "probe:no_figure", kind="1d", formats=("npz",),
            plugin_id="probe.export_owner3",
        )
        export = runtime.services.lookup(CORE_EXPORT)
        workspace = runtime.services.lookup(CORE_WORKSPACE)
        self.assertEqual(tuple(export.list_formats(page_id3)), ("npz",))
        no_fig = self.tmp_root / "no-figure.png"
        rejected = export.export_page(page_id3, "png", str(no_fig))
        self.assertFalse(rejected.ok)
        self.assertEqual(rejected.code, ErrorCode.UNSUPPORTED_FORMAT.value)
        self.assertFalse(no_fig.exists())
        direct_rejected = export_1d_result(ctx, Result1DExportRequest(
            page_id=page_id3, output_path=str(no_fig), kind="figure", fmt="png",
        ))
        self.assertFalse(direct_rejected.ok)
        self.assertEqual(direct_rejected.error_code, "unsupported_format")
        self.assertFalse(no_fig.exists())

        # 顶栏「导出」按第 3 阶段契约打开出版图窗口，不再是格式菜单；
        # 按页数据导出改由悬浮工具栏的「导出结果」承担，菜单与 list_formats 一致。
        self.assertTrue(workspace.activate_page(page_id3).ok)
        from bandscope.builtin.export.ui import export_toolbar_widget, tool_export_widget
        button = export_toolbar_widget(None, ctx)
        self.assertIsNone(button.menu())
        button.deleteLater()
        tool_button = tool_export_widget(None, ctx)
        menu_texts = [action.text() for action in tool_button.menu().actions()]
        self.assertEqual(menu_texts, ["导出为 NPZ…"])
        tool_button.deleteLater()

    def test_provider_payload_exception_is_explicit_and_never_falls_back(self):
        runtime = self._boot()

        def boom(page, format_id, data):
            raise RuntimeError("provider exploded")

        plugin, page_id = self._activate_probe(
            runtime, "probe:payload_boom", kind="2d",
            formats=("npz", "png", "custom"), payload_factory=boom,
        )
        export = runtime.services.lookup(CORE_EXPORT)
        for fmt, name in (("npz", "boom.npz"), ("png", "boom.png"), ("custom", "boom.bin")):
            target = self.tmp_root / name
            receipt = export.export_page(page_id, fmt, str(target))
            self.assertFalse(receipt.ok, fmt)
            self.assertEqual(receipt.code, ErrorCode.OUTPUT_VALIDATION_FAILED.value, fmt)
            self.assertIn("provider exploded", receipt.message)
            self.assertFalse(target.exists(), fmt)

        # 声明了出版图格式但未实现载荷，不得绕过提供者回退通用 PublicationExporter
        def not_implemented(page, format_id, data):
            raise NotImplementedError("no figure payload")

        plugin2, page_id2 = self._activate_probe(
            runtime, "probe:no_payload_figure", kind="1d", formats=("png",),
            payload_factory=not_implemented, plugin_id="probe.export_owner_np",
        )
        target = self.tmp_root / "no-payload.png"
        receipt = export.export_page(page_id2, "png", str(target))
        self.assertFalse(receipt.ok)
        self.assertEqual(receipt.code, ErrorCode.OUTPUT_VALIDATION_FAILED.value)
        self.assertIn("export_payload", receipt.message)
        self.assertFalse(target.exists())

    @staticmethod
    def _build_blender_report(metadata, final_path):
        reports = []
        project = metadata["project"]
        owner = ((project.get("layout") or {}).get("preset_owner")
                 or project["entry_order"][0])
        for scene in metadata["entries"]:
            entry_id = scene["entry_id"]
            owns_presets = entry_id == owner
            boxes, lights = project_report_boxes(metadata, entry_id)
            texts, text_lights = project_report_texts(metadata, entry_id)
            volume_material, volume_lights = project_report_volume(metadata, entry_id)
            presets = project["presets"] if owns_presets else {}
            reports.append({
                "entry_id": entry_id,
                "volume_filepath": f"//{Path(final_path).stem}.assets/{scene['assets']['vdb']}",
                "density_space": "OBJECT",
                "weak_signal_clipping": 0.0,
                "grid_names": ["density", "color"],
                "coordinates_present": bool(presets.get("coordinates", False)),
                "guide_frame": ({
                    "object": scene["guide_frame"]["object"],
                    "larger_than_axis_frame": True,
                    "encloses_data_bounds": True,
                } if presets.get("guide_frame") else {}),
                "axis_indicator": ({
                    "all_present": True,
                    "visible_by_default": True,
                    "style": "solid_world_axes",
                    "geometry_validated": True,
                    "axes": [
                        {"key": key, "role": role, "visible": True}
                        for key, role in zip(("X", "E", "Y"), ("horizontal", "vertical", "depth"))
                    ],
                } if presets.get("orientation") else {}),
                "box_presets": boxes,
                "box_lights": lights,
                "volume_material": volume_material,
                "volume_lights": volume_lights,
                "text_presets": texts,
                "text_lights": text_lights,
                "box_layout": project["box_layout"]["id"],
            })
        return {
            "blend_reopened": True,
            "render_samples": metadata["project"]["render"]["samples"],
            "volume_bounces": metadata["project"]["render"]["volume_bounces"],
            "box_layout": metadata["project"]["box_layout"],
            "entries": reports,
        }

    def _fake_blender_process(self, _job, job_path, _log_handle):
        payload = json.loads(Path(job_path).read_text(encoding="utf-8"))
        if payload.get("mode") == "update":
            for entry in payload["entries"]:
                Path(entry["vdb_path"]).write_bytes(b"VDB-updated")
            Path(payload["report_file"]).write_text(json.dumps({
                "project_checked": True, "blend_untouched": True, "vdb_staged": True,
            }), encoding="utf-8")
            return
        metadata = json.loads(Path(payload["metadata_file"]).read_text(encoding="utf-8"))
        Path(payload["output_blend"]).write_bytes(b"BLENDER-new")
        for entry in payload["entries"]:
            Path(entry["vdb_path"]).write_bytes(b"VDB-new")
        Path(payload["report_file"]).write_text(
            json.dumps(self._build_blender_report(metadata, Path(payload["output_blend"]))),
            encoding="utf-8",
        )

    def test_blender_project_single_multipage_batch_and_readback(self):
        runtime = self._boot()
        plugin_a, page_a = self._activate_probe(
            runtime, "probe:blender_3d_a", kind="3d", plugin_id="probe.blender_owner_a",
        )
        plugin_b, page_b = self._activate_probe(
            runtime, "probe:blender_3d_b", kind="3d", plugin_id="probe.blender_owner_b",
        )
        ctx = runtime.active_instance("builtin.export").context
        ctx.settings_store().set("blender_path", sys.executable)
        export = runtime.services.lookup(CORE_EXPORT)

        single_target = self.tmp_root / "single.blend"
        multipage_target = self.tmp_root / "multi.blend"
        batch_dir = self.tmp_root / "batch"
        with patch("bandscope.builtin.export.blender_export.probe_blender", return_value={}), \
                patch.object(BlenderExportJob, "_run_process", autospec=True,
                             side_effect=self._fake_blender_process):
            single = export.export_page(page_a, "blender_project", str(single_target))
            self.assertTrue(single.ok, single.message)
            self.assertEqual(single.path, str(single_target))
            self.assertEqual(single_target.read_bytes(), b"BLENDER-new")
            loaded_single = load_blender_project(str(single_target))
            self.assertEqual(loaded_single.schema_version, 13)
            self.assertEqual(len(loaded_single.entries), 1)
            self.assertEqual(loaded_single.entries[0].snapshot.source_page_id, page_a)

            multi = blender_support.export_blender_project(
                ctx, target_path=str(multipage_target), page_ids=[page_a, page_b],
            )
            self.assertEqual(str(multi.blend_path), str(multipage_target))
            loaded_multi = load_blender_project(str(multipage_target))
            self.assertEqual(len(loaded_multi.entries), 2)
            summary = blender_support.inspect_blender_project(str(multipage_target))
            self.assertEqual(summary["schema_version"], 13)
            self.assertEqual(summary["entry_ids"], ["entry-001", "entry-002"])

            outcomes = blender_support.export_blender_batch(
                ctx, [page_a, page_b], str(batch_dir),
            )
            self.assertEqual(len(outcomes), 2)
            for outcome in outcomes:
                self.assertTrue(outcome["ok"], outcome)
                self.assertTrue(Path(outcome["path"]).is_file())
                self.assertEqual(Path(outcome["path"]).suffix, ".blend")
                self.assertTrue(Path(outcome["assets_path"]).is_dir())
            self.assertTrue((batch_dir / "page-001.blend").is_file())
            self.assertTrue((batch_dir / "page-002.blend").is_file())
            self.assertTrue(blender_support.blender_script_path().is_file())

    def test_blender_project_update_preserves_blend_and_updates_assets(self):
        from tests.support.blender import write_fake_blender_project

        runtime = self._boot()
        plugin, page_id = self._activate_probe(
            runtime, "probe:blender_update_3d", kind="3d", plugin_id="probe.blender_update",
        )
        ctx = runtime.active_instance("builtin.export").context
        ctx.settings_store().set("blender_path", sys.executable)
        project_dir = self.tmp_root / "project"
        project_dir.mkdir()
        blend_path, _metadata = write_fake_blender_project(project_dir)
        original_blend = blend_path.read_bytes()
        original_scene = (project_dir / "合成工程.assets" / "scene.json").read_bytes()

        with patch("bandscope.builtin.export.blender_export.probe_blender", return_value={}), \
                patch.object(BlenderExportJob, "_run_process", autospec=True,
                             side_effect=self._fake_blender_process):
            result = blender_support.update_blender_project(
                ctx, str(blend_path), entry_page_ids={"entry-001": page_id},
                blender_path=sys.executable,
            )
        self.assertEqual(Path(result.blend_path).resolve(), blend_path.resolve())
        self.assertEqual(blend_path.read_bytes(), original_blend)
        self.assertNotEqual(
            (project_dir / "合成工程.assets" / "scene.json").read_bytes(), original_scene,
        )

    def test_blender_recipe_validate_merge_and_commit_via_persistence(self):
        from bandscope.core.blender_recipe import BlenderRecipeDocument, build_blender_recipe
        from bandscope.exporting.blender_project import BlenderProjectRequest
        from tests.support.blender import make_blender_snapshot
        from tests.builtin.test_persistence_support import write_synthetic_4d

        from bandscope.core.view_recipe import file_digest

        runtime = self._boot()
        fixture = write_synthetic_4d(self.tmp_root / "blender-recipe.npz")
        sha = file_digest(str(fixture["path"]))
        source_id = "blender-legacy-source"
        params = {"control_state": {"image": {"slider_time": {"value": 0}}}}
        from bandscope.core.view_recipe import FORMAT, digest, plain, state_digest
        node = plain({
            "operation": "home", "operation_version": 1, "source_id": source_id,
            "inputs": [], "params": params,
        })
        key = digest(node)
        legacy = plain({
            "format": FORMAT, "schema_version": 1, "app_version": "1.0.0",
            "primary_source_id": source_id,
            "sources": {source_id: {
                "source_id": source_id, "sha256": sha, "size": 128, "layout": {},
            }},
            "recipes": {key: node},
            "pages": [{
                "page_id": "home", "title": "原始视图", "page_kind": "home",
                "source_page_id": None, "params": copy.deepcopy(params), "recipe_id": key,
            }],
            "home_page_id": "home", "target_page_id": "home",
            "scopes": {"full": {
                "scope_id": "full", "is_full": True,
                "full_shape": [4, 3, 5, 4], "ranges": None, "generation": 0,
            }},
            "environment": {"denoise_methods": [], "denoise_controls": {}},
            "view_state": {}, "publication": {}, "results": {},
        })
        legacy["state_digest"] = state_digest(legacy)
        snapshot = make_blender_snapshot()
        snapshot.view_recipe = legacy
        recipe_doc = build_blender_recipe(BlenderProjectRequest([snapshot]))
        recipe_path = self.tmp_root / "recipe.blend.bsview.json"
        recipe_path.write_text(BlenderRecipeDocument(recipe_doc).dumps(), encoding="utf-8")
        validated = blender_support.validate_blender_recipe_document(str(recipe_path))
        self.assertEqual(validated["format"], "bandscope.blender-recipe")

        groups = blender_support.merge_blender_recipe_document(validated)
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]["document"]["primary_source_id"], source_id)
        self.assertEqual(groups[0]["states"][0]["target_page_id"], "home")
        from bandscope.exporting.publication_models import OutputOptions, resolve_style
        from bandscope.exporting.recipe_export import publication_record

        for code in ("de", None):
            record = publication_record(resolve_style("3d", "3d_minimal"),
                                        {"xlabel_text": ""}, OutputOptions(language=code))
            if code is None:
                record.pop("language")
            alternative_snapshot = copy.copy(snapshot)
            alternative_snapshot.view_recipe = dict(legacy, publication=record)
            alternative = build_blender_recipe(BlenderProjectRequest([alternative_snapshot]))
            group = blender_support.merge_blender_recipe_document(alternative)[0]
            self.assertEqual(group["states"][0]["publication"], record)

        workspace = runtime.services.lookup(CORE_WORKSPACE)
        before = len(workspace.list_pages())
        committed = blender_support.commit_blender_recipe(
            runtime.active_instance("builtin.export").context,
            str(recipe_path),
            source_paths={source_id: str(fixture["path"])},
        )
        self.assertTrue(committed["ok"], committed)
        self.assertEqual(len(committed["receipts"]), 1)
        self.assertTrue(committed["receipts"][0].ok, committed["receipts"][0].message)
        self.assertEqual(len(workspace.list_pages()), before + 1)
        self.assertIn("presets", committed["export_settings"])
        self.assertEqual(len(committed["selections"]), 1)
        restored_source_id, restored_page_id = committed["selections"][0]
        restored = workspace.get_page(restored_page_id)
        self.assertIsNotNone(restored)
        self.assertEqual(restored.source_id, restored_source_id)

    def test_blender_toolbar_opens_dialog_and_can_start_export(self):
        runtime = self._boot()
        plugin, page_id = self._activate_probe(
            runtime, "probe:blender_toolbar_3d", kind="3d", plugin_id="probe.blender_toolbar",
        )
        workspace = runtime.services.lookup(CORE_WORKSPACE)
        self.assertTrue(workspace.activate_page(page_id).ok)
        ctx = runtime.active_instance("builtin.export").context
        from bandscope.builtin.export import blender_panel, blender_project_dialog, ui
        self.assertIs(ui.BlenderExportPanel, blender_panel.BlenderExportPanel)
        self.assertIs(ui.BlenderProjectDialog, blender_project_dialog.BlenderProjectDialog)
        button = ui.blender_toolbar_widget(None, ctx)
        button.click()
        dialog = getattr(button, "_blender_dialog", None)
        self.assertIsNotNone(dialog)
        self.assertIsInstance(dialog, blender_project_dialog.BlenderProjectDialog)
        self.assertEqual(dialog.objectName(), "blender_project_dialog")
        panel = dialog.export_panel
        self.assertIsInstance(panel, blender_panel.BlenderExportPanel)
        self.assertEqual(panel.page_tree.topLevelItemCount(), 1)
        source_item = panel.page_tree.topLevelItem(0)
        self.assertEqual(source_item.childCount(), 1)
        self.assertEqual(source_item.child(0).data(0, Qt.UserRole), ("", page_id))
        self.assertEqual(panel.selected_keys(), [("", page_id)])
        target = self.tmp_root / "panel-export.blend"
        panel.path_edit.setText(str(target))
        panel.save_recipe_check.setChecked(False)
        executable = self.tmp_root / "blender.exe"
        executable.write_bytes(b"placeholder")
        from tests.support.blender import make_blender_snapshot
        snapshot = make_blender_snapshot()
        called = {}

        class FakeJob:
            def __init__(self, request, blender_path, output_path, **kwargs):
                called["request"] = request
                called["blender_path"] = blender_path
                called["output_path"] = output_path
                called["kwargs"] = dict(kwargs)

            def run(self):
                return None

        class FakePool:
            def start(self, task):
                called["task"] = task

        with patch.object(blender_panel, "detect_blender", return_value=str(executable)), \
                patch.object(blender_panel, "blender_version", return_value="4.2.0"), \
                patch.object(panel, "_freeze_selected", return_value=[snapshot]), \
                patch.object(panel, "_update_reference"), \
                patch.object(blender_panel, "BlenderProjectExportJob", FakeJob), \
                patch.object(blender_panel.QThreadPool, "globalInstance", return_value=FakePool()):
            self.assertTrue(panel.start_export(output_path=str(target), overwrite=True))
        self.assertEqual(called["output_path"], target)
        self.assertEqual(called["blender_path"], str(executable))
        self.assertEqual(len(called["request"].entries), 1)
        self.assertEqual(called["request"].entries[0].snapshot.source_page_id, "page-3d")
        self.assertFalse(called["kwargs"]["save_recipe"])
        self.assertIsNotNone(panel._task)
        self.assertIn("task", called)
        panel._on_failed("cancelled", True)
        panel._task = None
        dialog.reject()
        dialog.deleteLater()
        button.deleteLater()

    def test_direct_export_error_constants_summary_and_snapshot_helpers(self):
        from bandscope.builtin.export import direct as direct_support
        from tests.builtin.test_persistence_support import write_synthetic_4d

        self.assertEqual(direct_support.SOURCE_NOT_FOUND, "source_not_found")
        self.assertEqual(direct_support.SOURCE_CLOSING, "source_closing")
        self.assertEqual(direct_support.PAGE_NOT_FOUND, "page_not_found")
        self.assertEqual(direct_support.SOURCE_PAGE_MISMATCH, "source_page_mismatch")
        self.assertEqual(direct_support.UNSUPPORTED_PAGE_KIND, "unsupported_page_kind")
        self.assertEqual(direct_support.UNSUPPORTED_FORMAT, "unsupported_format")
        self.assertEqual(direct_support.EMPTY_RESULT, "empty_result")
        self.assertEqual(direct_support.EXPORT_NOT_ALLOWED, "export_not_allowed")
        self.assertEqual(direct_support.SOURCE_UNAVAILABLE, "source_unavailable")
        self.assertEqual(direct_support.RENDER_FAILED, "render_failed")
        self.assertEqual(direct_support.IO_ERROR, "io_error")
        self.assertIn("ai", direct_support.FIGURE_FORMATS)

        runtime = self._boot()
        plugin, page_id = self._activate_probe(runtime, "probe:direct_1d", kind="1d")
        ctx = runtime.active_instance("builtin.export").context
        csv_path = self.tmp_root / "direct-1d.csv"
        outcome = export_1d_result(ctx, Result1DExportRequest(
            page_id=page_id, output_path=str(csv_path), kind="data", fmt="csv",
        ))
        self.assertTrue(outcome.ok, outcome.error_message)
        self.assertIsInstance(outcome.model_summary, dict)
        json.dumps(outcome.to_dict())
        self.assertEqual(outcome.model_summary["xlabel"], "E (eV)")
        self.assertEqual(outcome.model_summary["shape"], [4])
        self.assertFalse(outcome.model_summary["e_flipped"])
        self.assertEqual(outcome.model_summary["page_kind"], "probe:direct_1d")
        self.assertEqual(outcome.model_summary["export_layout"], "single")
        self.assertTrue(outcome.model_summary["allow_tabular"])
        self.assertEqual(outcome.model_summary["curve_count"], 1)
        self.assertEqual(len(outcome.model_summary["curves"]), 1)
        self.assertEqual(len(outcome.model_summary["axes"]), 2)

        plugin2, page2 = self._activate_probe(
            runtime, "probe:direct_2d", kind="2d", plugin_id="probe.direct2",
        )
        map_path = self.tmp_root / "direct-2d.csv"
        map_outcome = export_map_result(ctx, MapExportRequest(
            page_id=page2, output_path=str(map_path), kind="data", fmt="csv",
        ))
        self.assertTrue(map_outcome.ok, map_outcome.error_message)
        self.assertEqual(map_outcome.value_label, "探针强度")
        self.assertEqual(map_outcome.shape, (4, 3))
        json.dumps(map_outcome.to_dict())

        table_path = self.tmp_root / "exact-map.csv"
        direct_support.write_snapshot_table(ctx, page2, str(table_path))
        lines = table_path.read_text(encoding="utf-8").splitlines()
        self.assertEqual(lines[0], "kx / ky,-2.0,0.0,2.0")
        self.assertEqual(lines[1], "-1.5,1.0,3.0,5.0")

        plugin3, page3 = self._activate_probe(
            runtime, "probe:direct_flip", kind="1d", plugin_id="probe.direct3", flipped=True,
        )
        self.assertTrue(direct_support.display_flip_for_target(ctx, page3))
        self.assertFalse(direct_support.display_flip_for_target(ctx, page_id))

        fixture = write_synthetic_4d(self.tmp_root / "direct-source.npz")
        shell = runtime.services.lookup(CORE_SHELL)
        loaded = shell.execute_command(
            "builtin.data.load_source", path=str(fixture["path"]), display_name="定向源",
        )
        self.assertTrue(loaded.ok, loaded)
        source_id = loaded.result.source_id
        mismatch = export_map_result(ctx, MapExportRequest(
            page_id=page2, source_id=source_id,
            output_path=str(self.tmp_root / "mismatch.csv"), kind="data", fmt="csv",
        ))
        self.assertFalse(mismatch.ok)
        self.assertEqual(mismatch.error_code, direct_support.SOURCE_PAGE_MISMATCH)
        missing_source = export_map_result(ctx, MapExportRequest(
            page_id=page2, source_id="no-such-source",
            output_path=str(self.tmp_root / "missing.csv"), kind="data", fmt="csv",
        ))
        self.assertEqual(missing_source.error_code, direct_support.SOURCE_NOT_FOUND)
        missing_page = export_map_result(ctx, MapExportRequest(
            page_id="no-such-page",
            output_path=str(self.tmp_root / "missing-page.csv"), kind="data", fmt="csv",
        ))
        self.assertEqual(missing_page.error_code, direct_support.PAGE_NOT_FOUND)

    def test_direct_export_styled_publication_and_extended_options(self):
        from bandscope.builtin.export import direct as direct_support
        from bandscope.exporting.publication_models import DEFAULT_STYLE_ID, OutputOptions

        runtime = self._boot()
        plugin, page_id = self._activate_probe(runtime, "probe:styled_1d", kind="1d")
        ctx = runtime.active_instance("builtin.export").context
        pdf_path = self.tmp_root / "styled.pdf"
        outcome = export_1d_result(ctx, Result1DExportRequest(
            page_id=page_id, output_path=str(pdf_path), kind="figure", fmt="pdf",
            style_id=DEFAULT_STYLE_ID["1d"], overrides={"title_text": "样式覆盖"},
            output_options=OutputOptions(width_mm=80.0, height_mm=60.0, dpi=120, fmt="pdf"),
        ))
        self.assertTrue(outcome.ok, outcome.error_message)
        self.assertTrue(pdf_path.read_bytes().startswith(b"%PDF"))
        self.assertNotIn("pdf", plugin.provider.payload_calls)

        plugin2, page2 = self._activate_probe(
            runtime, "probe:styled_2d", kind="2d", plugin_id="probe.styled2",
        )
        png_path = self.tmp_root / "styled.png"
        map_outcome = export_map_result(ctx, MapExportRequest(
            page_id=page2, output_path=str(png_path), kind="figure", fmt="png",
            output_options=OutputOptions(width_mm=50.0, height_mm=40.0, dpi=100, fmt="png"),
        ))
        self.assertTrue(map_outcome.ok, map_outcome.error_message)
        self.assertTrue(png_path.read_bytes().startswith(b"\x89PNG"))
        self.assertNotIn("png", plugin2.provider.payload_calls)

        ai_path = self.tmp_root / "styled.ai"
        with patch.object(
            direct_support, "_render_styled_publication",
            return_value=(True, None, "导出完成。"),
        ) as styled:
            ai_outcome = export_1d_result(ctx, Result1DExportRequest(
                page_id=page_id, output_path=str(ai_path), kind="figure", fmt="ai",
            ))
        self.assertTrue(ai_outcome.ok, ai_outcome.error_message)
        self.assertEqual(ai_outcome.fmt, "ai")
        self.assertEqual(styled.call_count, 1)
        self.assertNotIn("ai", plugin.provider.payload_calls)

        shared_path = self.tmp_root / "shared.csv"
        shared = export_1d_result(ctx, Result1DExportRequest(
            page_id=page_id, output_path=str(shared_path), kind="data", fmt="csv",
            shared_energy_csv=True,
        ))
        self.assertFalse(shared.ok)
        self.assertEqual(shared.error_code, direct_support.UNSUPPORTED_FORMAT)
        self.assertIn("shared_energy_csv", shared.error_message)
        self.assertFalse(shared_path.exists())

        bad_flip = export_1d_result(ctx, Result1DExportRequest(
            page_id=page_id, output_path=str(self.tmp_root / "flip.csv"), kind="data",
            fmt="csv", display_e_flip=True,
        ))
        self.assertFalse(bad_flip.ok)
        self.assertEqual(bad_flip.error_code, ErrorCode.INVALID_PARAMS.value)
        ok_flip = export_1d_result(ctx, Result1DExportRequest(
            page_id=page_id, output_path=str(self.tmp_root / "flip-ok.csv"), kind="data",
            fmt="csv", display_e_flip=False,
        ))
        self.assertTrue(ok_flip.ok, ok_flip.error_message)

    def test_blender_recipe_sha_mismatch_and_format_dispatch(self):
        from bandscope.core.blender_recipe import BlenderRecipeDocument, build_blender_recipe
        from bandscope.core.view_recipe import file_digest
        from bandscope.exporting.blender_project import BlenderProjectRequest
        from tests.support.blender import make_blender_snapshot
        from tests.builtin.test_persistence_support import write_synthetic_4d

        runtime = self._boot()
        ctx = runtime.active_instance("builtin.export").context
        workspace = runtime.services.lookup(CORE_WORKSPACE)
        fixture = write_synthetic_4d(self.tmp_root / "dispatch-recipe.npz")
        sha = file_digest(str(fixture["path"]))
        source_id = "dispatch-source"
        legacy = _legacy_view_recipe(source_id, sha)
        snapshot = make_blender_snapshot()
        snapshot.view_recipe = legacy
        recipe_doc = build_blender_recipe(BlenderProjectRequest([snapshot]))
        good = self.tmp_root / "good.blend.bsview.json"
        good.write_text(BlenderRecipeDocument(recipe_doc).dumps(), encoding="utf-8")
        bad_snapshot = make_blender_snapshot()
        bad_snapshot.view_recipe = _legacy_view_recipe(source_id, "0" * 64)
        bad_doc = build_blender_recipe(BlenderProjectRequest([bad_snapshot]))
        bad = self.tmp_root / "bad.blend.bsview.json"
        bad.write_text(BlenderRecipeDocument(bad_doc).dumps(), encoding="utf-8")
        before_pages = len(workspace.list_pages())
        before_sources = len(workspace.list_sources())
        failed = blender_support.load_recipe_by_format(
            ctx, str(bad), source_paths={source_id: str(fixture["path"])},
        )
        self.assertFalse(failed["ok"])
        self.assertEqual(failed["code"], "recipe_invalid")
        self.assertIn("SHA-256", failed["message"])
        self.assertEqual(len(workspace.list_pages()), before_pages)
        self.assertEqual(len(workspace.list_sources()), before_sources)
        loaded = blender_support.load_recipe_by_format(
            ctx, str(good), source_paths={source_id: str(fixture["path"])},
        )
        self.assertTrue(loaded["ok"], loaded)
        self.assertEqual(loaded["format"], "bandscope.blender-recipe")
        self.assertEqual(len(workspace.list_pages()), before_pages + 1)

        persistence = runtime.services.lookup(CORE_PERSISTENCE)
        view_path = self.tmp_root / "view.bsview.json"
        saved = persistence.save_recipe(str(view_path))
        self.assertTrue(saved.ok, saved.message)
        before_view = len(workspace.list_pages())
        view_loaded = blender_support.load_recipe_by_format(ctx, str(view_path))
        self.assertTrue(view_loaded["ok"], view_loaded)
        self.assertEqual(view_loaded["format"], "bandscope.view")
        self.assertEqual(len(workspace.list_pages()), before_view + 1)

        unknown = self.tmp_root / "unknown.json"
        unknown.write_text(json.dumps({"format": "bandscope.unknown"}), encoding="utf-8")
        rejected = blender_support.load_recipe_by_format(ctx, str(unknown))
        self.assertFalse(rejected["ok"])
        self.assertEqual(rejected["code"], "recipe_invalid")

    def test_blender_recipe_display_override_and_export_settings_backfill(self):
        from bandscope.core.blender_recipe import BlenderRecipeDocument, build_blender_recipe
        from bandscope.core.display_style import (
            create_display_state, new_display_style,
        )
        from bandscope.core.view_recipe import file_digest
        from bandscope.exporting.blender_project import BlenderProjectRequest
        from bandscope.builtin.export.blender_project_dialog import BlenderProjectDialog
        from tests.support.blender import make_blender_snapshot
        from tests.builtin.test_persistence_support import write_synthetic_4d

        runtime = self._boot()
        fixture = write_synthetic_4d(self.tmp_root / "override-recipe.npz")
        sha = file_digest(str(fixture["path"]))
        source_id = "override-source"
        state = create_display_state(new_display_style(levels=(0.0, 50.0, 100.0)))
        state["regions"] = [{
            "region_id": "removed-region", "enabled": True,
            "view": "3d", "axes": ["X", "Y", "E"],
            "bounds": [0, 1, 0, 1, 0, 1],
            "volume_bounds": [0, 1, 0, 1, 0, 1],
            "projection_visible": True,
        }]
        params = {
            "control_state": {
                "image": {"slider_time": {"value": 0}},
                "render": {
                    "s_low": {"value": 0.0}, "s_gamma": {"value": 50.0}, "s_up": {"value": 100.0},
                },
            },
            "local_enhancement": state,
            "opacity_multiplier": [1.0, 1.0],
            "_restored_effect": True,
        }
        legacy = _legacy_view_recipe(source_id, sha, params=params)
        snapshot = make_blender_snapshot(levels=(5.0, 60.0, 90.0), cmap_name="viridis")
        snapshot.levels_params = (5.0, 60.0, 90.0)
        snapshot.payload["display"] = {
            "background_style": new_display_style(levels=(5.0, 60.0, 90.0)),
            "resolved_range": None,
            "state": None,
            "resolved": False,
        }
        snapshot.payload["enhancement"] = None
        snapshot.payload["opacity_multiplier"] = None
        snapshot.view_recipe = legacy
        presets = {
            "coordinates": True, "guide_frame": False, "orientation": True,
            "thin_boxes": False, "text_presets": True,
        }
        recipe_doc = build_blender_recipe(
            BlenderProjectRequest([snapshot], presets, volume_mode="hybrid_lit"),
            display_overrides={"entry-001": None},
        )
        recipe_path = self.tmp_root / "override.blend.bsview.json"
        recipe_path.write_text(BlenderRecipeDocument(recipe_doc).dumps(), encoding="utf-8")
        ctx = runtime.active_instance("builtin.export").context
        workspace = runtime.services.lookup(CORE_WORKSPACE)
        committed = blender_support.commit_blender_recipe(
            ctx, str(recipe_path), source_paths={source_id: str(fixture["path"])},
        )
        self.assertTrue(committed["ok"], committed)
        self.assertEqual(len(committed["selections"]), 1)
        _source_id, page_id = committed["selections"][0]
        page = workspace.get_page(page_id)
        self.assertIsNotNone(page)
        restored = dict((page.provenance or {}).get("params") or {})
        self.assertFalse(restored.get("_restored_effect", False))
        state = dict(restored.get("local_enhancement") or {})
        self.assertEqual(state.get("regions"), [])
        levels = tuple(float(value) for value in (state.get("background") or {}).get("levels", ()))
        self.assertEqual(levels, (5.0, 60.0, 90.0))
        self.assertEqual(restored.get("colormap"), "viridis")
        self.assertIsNone(restored.get("opacity_multiplier"))
        render = (restored.get("control_state") or {}).get("render") or {}
        self.assertEqual(render["s_low"]["value"], 5.0)
        self.assertEqual(render["s_gamma"]["value"], 60.0)
        self.assertEqual(render["s_up"]["value"], 90.0)
        display_style = dict(restored.get("display_style") or {})
        self.assertEqual(
            tuple(float(value) for value in display_style.get("levels", ())),
            (5.0, 60.0, 90.0),
        )

        dialog = BlenderProjectDialog(ctx, None)
        self.assertTrue(dialog.apply_recipe_result(committed))
        panel = dialog.export_panel
        self.assertEqual(panel.selected_volume_mode(), "hybrid_lit")
        self.assertFalse(panel.selected_presets()["guide_frame"])
        self.assertIn(tuple(committed["selections"][0]), panel.selected_keys())
        dialog.reject()
        dialog.deleteLater()

    def test_exporter_registry_contributions(self):
        runtime = self._boot()
        exporters = tuple(runtime.extensions.contributions(EXT_EXPORTERS))
        by_id = {getattr(item, "exporter_id", ""): item for item in exporters}
        self.assertIn("builtin.export.tabular", by_id)
        self.assertIn("builtin.export.publication", by_id)
        self.assertIn("csv", tuple(by_id["builtin.export.tabular"].supported_formats))
        self.assertIn("png", tuple(by_id["builtin.export.publication"].supported_formats))
        self.assertEqual(getattr(by_id["builtin.export.tabular"], "exporter_id", ""), TabularExporter.exporter_id)
        # 导出器按 ext 注册且元数据完整
        for item in exporters:
            self.assertTrue(str(getattr(item, "display_name", "") or ""))
            self.assertTrue(tuple(getattr(item, "supported_formats", ()) or ()))


if __name__ == "__main__":
    unittest.main()
