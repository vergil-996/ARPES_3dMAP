# -*- coding: utf-8 -*-
"""builtin.export 出版图侧 2.0 契约桥接测试：ui 再导出、宿主设置适配与快照抓取。"""
import os
import unittest
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
from PyQt5.QtWidgets import QApplication

from bandscope.builtin.export.publication_dialog import PublicationExportDialog
from bandscope.builtin.export.service import ExportService
from bandscope.contracts.data import AxisSpec, DataKind, DataScope, DataSnapshot
from bandscope.contracts.services import (
    CORE_DATA,
    CORE_PERSISTENCE,
    CORE_WORKSPACE,
    EXT_PAGE_TYPES,
)


def _axis(role, label, unit, values):
    arr = np.asarray(values, dtype=np.float64)
    diffs = np.diff(arr)
    return AxisSpec(
        role=role,
        label=label,
        unit=unit,
        values=arr,
        is_monotonic=bool(diffs.size == 0 or np.all(diffs > 0) or np.all(diffs < 0)),
        is_uniform=bool(diffs.size == 0 or np.allclose(diffs, diffs[0], rtol=1e-9, atol=1e-12)),
    )


class _DictStore:
    def __init__(self):
        self.data = {}

    def get(self, key, default=None):
        return self.data.get(key, default)

    def set(self, key, value):
        self.data[key] = value

    def delete(self, key):
        self.data.pop(key, None)


class _FakeProvider:
    page_kind = "probe_page"
    display_name = "探针"
    export_formats = ("png",)

    def __init__(self, kind):
        self.kind = kind

    @staticmethod
    def _enhancement(shape):
        style = {
            "levels": (5.0, 40.0, 95.0),
            "opacity_mode": "线性",
            "colormap_range": (0.0, 1.0),
        }
        return {
            "color": np.ones(shape, dtype=np.float32),
            "alpha": np.ones(shape, dtype=np.float32),
            "active": True,
            "background_style": style,
            "background_range": (1.0, 12.0),
            "background_level_info": {"data_min": 1.0, "data_max": 12.0},
            "regions": [],
            "revision": 0,
        }

    def compute_render_model(self, page, data, cancel):
        if self.kind == "1d":
            return DataSnapshot(
                scope=DataScope.DISPLAYED_CURRENT,
                kind=DataKind.CURVE_1D,
                source_id="probe-source",
                array=np.array([1.0, 2.0, 3.0, 2.0]),
                axes=(
                    _axis("E", "E", "eV", np.linspace(-1.0, 1.0, 4)),
                    _axis("Y", "Intensity", "a.u.", np.arange(4)),
                ),
                data_generation=1,
                page_id=str(getattr(page, "page_id", "") or ""),
                metadata={"xlabel": "E (eV)", "ylabel": "Intensity (a.u.)"},
            )
        if self.kind == "3d":
            vol = np.arange(2 * 3 * 4, dtype=np.float64).reshape(2, 3, 4) + 1.0
            return DataSnapshot(
                scope=DataScope.DISPLAYED_CURRENT,
                kind=DataKind.VOLUME_3D,
                source_id="probe-source",
                array=vol,
                axes=(
                    _axis("X", "kx", "Å⁻¹", np.linspace(-1.0, 1.0, 2)),
                    _axis("Y", "ky", "Å⁻¹", np.linspace(-2.0, 2.0, 3)),
                    _axis("E", "E", "eV", np.linspace(1.0, -1.0, 4)),
                ),
                data_generation=1,
                page_id=str(getattr(page, "page_id", "") or ""),
                metadata={
                    "time_range": [1, 2],
                    "time_interval": [0.1, 0.2],
                    "frame_index": 1,
                    "enhancement": self._enhancement(vol.shape),
                },
            )
        data_array = np.arange(12, dtype=np.float64).reshape(3, 4) * 0.5 + 1.0
        return DataSnapshot(
            scope=DataScope.DISPLAYED_CURRENT,
            kind=DataKind.MAP_2D,
            source_id="probe-source",
            array=data_array,
            axes=(
                _axis("X", "kx", "Å⁻¹", np.array([-1.5, -0.5, 0.5, 1.5])),
                _axis("Y", "ky", "Å⁻¹", np.array([-2.0, 0.0, 2.0])),
            ),
            data_generation=1,
            page_id=str(getattr(page, "page_id", "") or ""),
            metadata={
                "xlabel": "kx (Å⁻¹)",
                "ylabel": "ky (Å⁻¹)",
                "value_label": "探针强度",
                "value_unit": "a.u.",
                "enhancement": self._enhancement(data_array.shape),
            },
        )


class _FakeCtx:
    def __init__(self, store=None, services=None, provider=None):
        self.store = store or _DictStore()
        self.services = dict(services or {})
        self.provider = provider
        self.plugin_id = "builtin.export"

    def settings_store(self):
        return self.store

    def get_service(self, service_id, required=False):
        return self.services.get(service_id)

    def contributions(self, extension_point):
        if extension_point == EXT_PAGE_TYPES and self.provider is not None:
            return (self.provider,)
        return ()


class _FakeWorkspace:
    def __init__(self, page):
        self.page = page

    def active_page(self):
        return self.page

    def get_page(self, page_id):
        return self.page if page_id == self.page.page_id else None


class PublicationDialogBridgeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_ui_reexports_full_dialog_and_curve_editor(self):
        from bandscope.builtin.export import curve_style_editor, publication_dialog, ui

        self.assertIs(ui.PublicationExportDialog, publication_dialog.PublicationExportDialog)
        self.assertIs(ui.CurveStyleEditor, curve_style_editor.CurveStyleEditor)

    def test_dialog_uses_plugin_context_settings_and_export_service(self):
        snapshot = SimpleNamespace()
        page = SimpleNamespace(page_id="page-bridge", page_kind="probe_page")
        calls = []

        class _FakeExport:
            def capture_publication_snapshot(self, page_id):
                calls.append(page_id)
                return snapshot

        store = _DictStore()
        ctx = _FakeCtx(
            store=store,
            services={
                CORE_WORKSPACE: _FakeWorkspace(page),
            },
        )
        ctx.services["core.export"] = _FakeExport()
        dialog = PublicationExportDialog(None, ctx=ctx)
        self.addCleanup(dialog.deleteLater)
        # 设置经 PluginSettingsStore 适配为 QSettings 风格
        dialog.settings.setValue("probe/key", "value")
        self.assertEqual(store.get("probe/key"), "value")
        self.assertEqual(dialog.settings.value("probe/key", None, type=str), "value")
        # 打开面板经 IExportService 抓取快照，不依赖 1.x 主窗口字段
        captured = {}
        dialog._adopt_snapshot = lambda snap: captured.setdefault("snapshot", snap)
        dialog.show = lambda: None
        dialog.raise_ = lambda: None
        dialog.activateWindow = lambda: None
        self.assertTrue(dialog.open_for_current_view())
        self.assertEqual(calls, ["page-bridge"])
        self.assertIs(captured["snapshot"], snapshot)

    def test_capture_publication_snapshot_builds_1d_2d_3d(self):
        from types import SimpleNamespace as _NS
        from bandscope.core.display_style import new_display_style
        from bandscope.core.view_recipe import FORMAT

        style = new_display_style(levels=(5.0, 40.0, 95.0), opacity_points=[[0.0, 0.0], [1.0, 1.0]])
        params = {
            "display_style": style,
            "colormap": "viridis",
            "camera_pose": {"azimuth": 30.0, "elevation": 20.0, "roll": 10.0, "distance": 240.0},
            "render_quality": {"mode": "explicit", "samples": 64},
        }
        page = SimpleNamespace(
            page_id="p1", page_kind="probe_page", title="探针页",
            provenance={"params": params},
        )
        recipe_document = {
            "format": FORMAT,
            "schema_version": 8,
            "app_version": "2.0.0",
            "pages": [{
                "page_id": "p1", "parent_page_id": None, "page_kind": "probe_page",
                "owner_plugin_id": "probe", "plugin_version": "2.0.0",
                "plugin_schema_version": 1, "title": "探针页",
                "display_state": {},
                "payload": {"marker": 3}, "provenance": {},
            }],
            "sources": [{"source_id": "probe-source", "sha256": "0" * 64, "size": 1, "layout": {}}],
            "views": [],
            "extra": {"target_page_id": "p1"},
        }

        class _FakePersistence:
            def __init__(self):
                self.calls = []

            def capture_view_recipe(self, page_id):
                self.calls.append(page_id)
                return recipe_document

        for kind, family in (("1d", "1d"), ("2d", "2d"), ("3d", "3d")):
            with self.subTest(kind=kind):
                provider = _FakeProvider(kind)
                persistence = _FakePersistence()
                ctx = _FakeCtx(
                    services={
                        CORE_WORKSPACE: _FakeWorkspace(page),
                        CORE_DATA: None,
                        CORE_PERSISTENCE: persistence,
                    },
                    provider=provider,
                )
                service = ExportService(ctx)
                snapshot = service.capture_publication_snapshot("p1")
                self.assertEqual(snapshot.view_family, family)
                self.assertEqual(snapshot.source_page_id, "p1")
                self.assertEqual(snapshot.source_page_title, "探针页")
                self.assertEqual(snapshot.source_session_id, "probe-source")
                self.assertEqual(persistence.calls, ["p1"])
                self.assertIsNotNone(snapshot.view_recipe)
                self.assertEqual(snapshot.recipe_error, "")
                self.assertEqual(snapshot.view_recipe["schema_version"], 8)
                self.assertEqual(snapshot.view_recipe["extra"]["target_page_id"], "p1")
                # 当前显示样式 / 色阶 / 渲染质量同时冻结
                self.assertEqual(snapshot.cmap_name, "viridis")
                self.assertEqual(tuple(snapshot.levels_params), (5.0, 40.0, 95.0))
                self.assertEqual(snapshot.payload["render_quality"], params["render_quality"])
                if kind == "1d":
                    self.assertEqual(snapshot.view, "1d")
                    self.assertEqual(len(snapshot.payload["curve"]["y"]), 4)
                    self.assertEqual(snapshot.payload["xlabel"], "E (eV)")
                    self.assertEqual(snapshot.payload["ylabel"], "Intensity (a.u.)")
                elif kind == "2d":
                    self.assertEqual(snapshot.view, "2d")
                    self.assertEqual(snapshot.payload["image"].shape, (3, 4))
                    self.assertEqual(snapshot.payload["extent"][:2], (-1.5, 1.5))
                    self.assertEqual(snapshot.payload["title"], "探针页")
                    self.assertEqual(snapshot.payload["xlabel"], "kx (Å⁻¹)")
                    self.assertEqual(snapshot.payload["ylabel"], "ky (Å⁻¹)")
                    self.assertEqual(snapshot.payload["intensity_label"], "Background intensity (a.u.)")
                    self.assertTrue(snapshot.payload["enhancement"]["active"])
                    self.assertEqual(
                        snapshot.payload["display"]["background_style"]["levels"],
                        (5.0, 40.0, 95.0),
                    )
                else:
                    self.assertEqual(snapshot.view, "3d")
                    self.assertEqual(snapshot.payload["full_shape"], (2, 3, 4))
                    self.assertEqual(snapshot.payload["volume"].shape, (2, 3, 4))
                    self.assertEqual(
                        snapshot.payload["axis_titles"],
                        ["kx (Å⁻¹)", "ky (Å⁻¹)", "E (eV)"],
                    )
                    # 真实相机位姿与向量一致
                    from bandscope.core.camera_pose import vectors_from_pose

                    self.assertEqual(snapshot.camera["pose"]["azimuth"], 30.0)
                    self.assertEqual(snapshot.camera["pose"]["distance"], 240.0)
                    position, view_up = vectors_from_pose(
                        30.0, 20.0, 10.0, 240.0, (100.0, 100.0, 100.0)
                    )
                    np.testing.assert_allclose(snapshot.camera["position"], position, atol=1e-6)
                    np.testing.assert_allclose(snapshot.camera["view_up"], view_up, atol=1e-6)
                    # 时间区间 / 增强冻结
                    self.assertEqual(snapshot.payload["time_range"], [1, 2])
                    self.assertEqual(snapshot.payload["time_interval"], [0.1, 0.2])
                    self.assertEqual(snapshot.home_frame_index, 1)
                    self.assertTrue(snapshot.payload["enhancement"]["active"])
                    self.assertEqual(tuple(snapshot.payload["enhancement"]["color"].shape), (2, 3, 4))


if __name__ == "__main__":
    unittest.main()
