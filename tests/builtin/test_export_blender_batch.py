# -*- coding: utf-8 -*-
"""R12E1：Blender 批量枚举/快照迁入后由页型提供者声明候选，经公开契约冻结。"""
import threading
import unittest
from types import SimpleNamespace

import numpy as np

from bandscope.builtin.export.blender_batch import (
    BlenderFreezeError,
    BlenderPageCandidate,
    capture_blender_snapshots,
    list_blender_pages,
)
from bandscope.contracts.data import AxisSpec, DataKind, DataScope, DataSnapshot
from bandscope.contracts.services import CORE_EXPORT, CORE_WORKSPACE, EXT_PAGE_TYPES


def _axis(role, label, unit, values):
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


class _Workspace:
    def __init__(self, pages):
        self.pages = {page.page_id: page for page in pages}
        self.sources = [SimpleNamespace(source_id="source-a", display_name="数据 A")]
        self.active_id = "page-home"

    def list_sources(self):
        return list(self.sources)

    def list_pages(self):
        return list(self.pages.values())

    def get_page(self, page_id):
        return self.pages.get(page_id)

    def active_page(self):
        return self.pages.get(self.active_id)


class _ExportService:
    def __init__(self):
        self.captured = []

    def capture_page_snapshot(self, page_id):
        self.captured.append(page_id)
        volume = np.arange(24, dtype=np.float32).reshape(2, 3, 4) * 0.1 + 0.1
        return DataSnapshot(
            scope=DataScope.DISPLAYED_CURRENT,
            kind=DataKind.VOLUME_3D,
            source_id="source-a",
            array=volume,
            axes=(
                _axis("X", "kx", "Å⁻¹", [-1.0, 1.0]),
                _axis("Y", "ky", "Å⁻¹", [-2.0, 0.0, 2.0]),
                _axis("E", "E", "eV", [1.0, 0.5, 0.0, -0.5]),
            ),
            data_generation=3,
            page_id=page_id,
        )


def _page(page_id, page_kind, title):
    return SimpleNamespace(
        page_id=page_id, page_kind=page_kind, source_id="source-a",
        title=title, provenance={},
    )


class BlenderBatchPublicContractTests(unittest.TestCase):
    def setUp(self):
        self.pages = [
            _page("page-home", "builtin:home", "主页"),
            _page("page-2d", "builtin:second_derivative", "二阶导数"),
            _page("page-plugin", "custom:blender_page", "插件 3D"),
            _page("page-missing", "missing:placeholder", "缺失插件占位"),
        ]
        self.providers = [
            SimpleNamespace(page_kind="builtin:home", surface_kind="3d", export_formats=()),
            SimpleNamespace(
                page_kind="builtin:second_derivative", surface_kind="2d",
                export_formats=("npz",),
            ),
            SimpleNamespace(
                page_kind="custom:blender_page", surface_kind="custom_widget",
                export_formats=("blender_project",),
            ),
            SimpleNamespace(
                page_kind="missing:placeholder", surface_kind="3d",
                export_formats=("blender_project",), is_missing_plugin_placeholder=True,
            ),
        ]
        self.workspace = _Workspace(self.pages)
        self.export = _ExportService()
        self.services = {CORE_WORKSPACE: self.workspace, CORE_EXPORT: self.export}
        self.ctx = SimpleNamespace(
            get_service=lambda service_id, required=False: self.services.get(service_id),
            contributions=lambda point: tuple(self.providers) if point == EXT_PAGE_TYPES else (),
        )

    def test_candidates_are_declared_by_page_type_providers(self):
        candidates = list_blender_pages(self.ctx)
        self.assertEqual(
            [candidate.key for candidate in candidates],
            [("source-a", "page-home"), ("source-a", "page-plugin")],
        )
        self.assertEqual(candidates[0].source_title, "数据 A")
        self.assertEqual(candidates[0].display_title, "数据 A → 主页")
        self.assertTrue(candidates[0].current)
        self.assertFalse(candidates[1].current)
        self.assertTrue(all(isinstance(item, BlenderPageCandidate) for item in candidates))

    def test_capture_uses_export_contract_deduplicates_and_reports_progress(self):
        progress = []
        snapshots = capture_blender_snapshots(
            self.ctx,
            [("source-a", "page-plugin"), ("source-a", "page-home"), ("source-a", "page-plugin")],
            progress=lambda index, total, text: progress.append((index, total, text)),
        )
        self.assertEqual(len(snapshots), 2)
        self.assertEqual(self.export.captured, ["page-plugin", "page-home"])
        self.assertEqual([snapshot.source_page_id for snapshot in snapshots], ["page-plugin", "page-home"])
        self.assertTrue(all(snapshot.view == "3d" and snapshot.view_family == "3d" for snapshot in snapshots))
        self.assertTrue(all(snapshot.source_session_id == "source-a" for snapshot in snapshots))
        self.assertEqual(snapshots[0].payload["volume"].shape, (2, 3, 4))
        self.assertEqual(progress[0], (0, 2, "冻结 数据 A → 插件 3D"))
        self.assertEqual(progress[-1], (2, 2, "全部页面已冻结"))

    def test_invalid_empty_and_cancelled_selections_are_rejected(self):
        with self.assertRaisesRegex(BlenderFreezeError, "页面不可导出或已失效"):
            capture_blender_snapshots(self.ctx, [("source-a", "page-2d")])
        with self.assertRaisesRegex(BlenderFreezeError, "请至少勾选一个 3D 页面"):
            capture_blender_snapshots(self.ctx, [])
        cancelled = threading.Event()
        cancelled.set()
        with self.assertRaisesRegex(BlenderFreezeError, "取消"):
            capture_blender_snapshots(
                self.ctx, [("source-a", "page-home")], cancel_event=cancelled,
            )
        self.assertEqual(self.export.captured, [])


if __name__ == "__main__":
    unittest.main()
