"""多数据源与非当前页的无弹窗定向 1D 导出（方向 C → D 闭环验收）。

两份合成数据源：甲源的 E 轴按索引坐标输出，乙源的 E 轴带 eV 单位。在乙源前台停驻
时用方向 C 的统一分析入口在甲源后台生成单框／多框 EDC，再用 export_1d_result 定向
导出数据文件与出版图；切回甲源按桌面路径导出逐项对照。测试只用合成数据，不读本机
实验文件，也不改写任何源码。
"""
import contextlib
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
from PyQt5.QtWidgets import QApplication
from scipy.io import loadmat

import bandscope.app.refactored_app as refactored_app
from bandscope.app.analysis_operations import EdcAnalysisRequest, run_selection_edc
from bandscope.app.result_export_operations import (
    EMPTY_RESULT,
    EXPORT_NOT_ALLOWED,
    IO_ERROR,
    PAGE_NOT_FOUND,
    RENDER_FAILED,
    SOURCE_CLOSING,
    SOURCE_NOT_FOUND,
    SOURCE_PAGE_MISMATCH,
    SOURCE_UNAVAILABLE,
    UNSUPPORTED_FORMAT,
    UNSUPPORTED_PAGE_KIND,
    Result1DExportRequest,
    export_1d_result,
)
from bandscope.core.axis_interval import AxisInterval
from bandscope.core.crop_model import CropSelection
from bandscope.ui.result_workspace import AnalysisPageSpec
from tests.support.view_recipe import control_window, synthetic_npz

#: 甲源冻结的 E 轴按索引坐标输出，乙源是按文件坐标 + eV 单位输出。
INDEX_E_LABEL = "E (index)"
EV_E_LABEL = "E (eV)"


def _left_box():
    return CropSelection("3d", ("X", "Y", "E"), (-1.0, -0.5, -2.0, 2.0, -1.0, 1.0))


def _right_box():
    return CropSelection("3d", ("X", "Y", "E"), (0.5, 1.0, 0.0, 2.0, -1.0, 1.0))


def _series_keys(export_data):
    """单曲线页写 E/intensity；冻结 EDC 曲线族（含单条对数曲线）写 E_1/intensity_1。"""
    if "E" in export_data and "intensity" in export_data:
        return "E", "intensity"
    return "E_1", "intensity_1"


class _ExportFixture(unittest.TestCase):
    """真实主窗口 + 两份合成数据源；不依赖 GPU 画布与用户设置。"""

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.out = self.root / "out"
        self.out.mkdir()
        self.first_path = self.root / "alpha.npz"
        self.second_path = self.root / "beta.npz"
        synthetic_npz(self.first_path, seed=21)
        synthetic_npz(self.second_path, seed=22)
        self.window = control_window()
        # 清理顺序（LIFO）：关窗 → 等后台摘要线程读完临时文件 → 删目录。
        self.addCleanup(self.temp.cleanup)
        self.addCleanup(self._settle_background_readers)
        self.addCleanup(self.window.close)

    def _settle_background_readers(self):
        deadline = time.monotonic() + 2.0
        pending = []
        for session in list(self.window.source_manager):
            core = (session.state or {}).get("core")
            identity = getattr(core, "source_identity", None)
            if identity is not None:
                pending.append(identity.future)
        identity = getattr(self.window.core, "source_identity", None)
        if identity is not None:
            pending.append(identity.future)
        for future in pending:
            try:
                future.result(timeout=max(0.0, deadline - time.monotonic()))
            except Exception:
                pass
        time.sleep(0.05)

    # ------------------------------------------------------------------ 构造
    def _load(self, path):
        self.assertTrue(self.window.load_data(str(path)))
        identity = self.window.core.source_identity
        if identity is not None and identity.future is not None:
            identity.future.result(timeout=30)
        return self.window.source_manager.active_id

    def _set_range(self, spec, low, up):
        coords = self.window.core.coords["delay"]
        spec.params["time_interval"] = AxisInterval.from_indices(
            coords, low, up, locked=low == up, axis_key="delay"
        ).as_dict()
        self.window._bind_time_interval(spec, animate=False)
        self._refresh()

    def _refresh(self):
        self.window.global_refresh()
        self.app.processEvents()

    def _activate(self, page_id):
        self.window.left_workspace.activate_page(page_id)
        self.app.processEvents()
        self._refresh()

    def _give_front_focus(self):
        """离屏模式没有活动窗口，但窗口级焦点可测：先把焦点放到前台页面树。"""
        self.window.left_workspace.page_tree.setFocus()
        self.app.processEvents()
        self.assertIsNotNone(self.window.focusWidget())

    def _set_e_axis_metadata(self, source, unit):
        """把当前活动源的 E 轴坐标来源／单位改成给定值（合成源的真实元数据）。"""
        self.window.core.coord_sources["E"] = source
        self.window.core.coord_units["E"] = unit

    def _prepare_two_sources(self):
        first_id = self._load(self.first_path)
        first_home = self.window.left_workspace.current_spec()
        self._set_e_axis_metadata("index", None)
        self._set_range(first_home, 0, 1)

        second_id = self._load(self.second_path)
        self.assertNotEqual(second_id, first_id)
        self._set_e_axis_metadata("file", "eV")
        second_home = self.window.left_workspace.current_spec()
        self._set_range(second_home, 1, 1)
        return first_id, first_home, second_id, second_home

    def _background_edc(self, source_id, page_id, selections):
        outcome = run_selection_edc(
            self.window,
            EdcAnalysisRequest(
                source_id=source_id,
                page_id=page_id,
                selections=list(selections),
                register=True,
                activate=False,
            ),
        )
        self.assertTrue(outcome.ok, outcome.error_message)
        self.assertFalse(outcome.activated)
        self.assertEqual(outcome.source_id, source_id)
        return outcome

    def _session_page(self, session_id, page_id):
        session = self.window.source_manager.get(session_id)
        self.assertIsNotNone(session)
        for spec in session.state["workspace"]["pages"]:
            if spec.page_id == page_id:
                return spec
        self.fail(f"数据源 {session_id} 里找不到页面 {page_id}")
        return None

    def _add_axis_page(self, source, axis_index=2):
        spec = self.window._build_canvas_axis_slice_spec(source, axis_index)
        self.assertIsNotNone(spec)
        self.window.left_workspace.add_page(spec)
        self.app.processEvents()
        self._refresh()
        return spec

    def _add_slice_dos_comparison_page(self):
        """非 EDC 的普通叠加比较页：两条 slice_dos 曲线共享同一横轴。"""
        x_values = np.linspace(0.0, 2.0, 4)
        base = {
            "curve_kind": "slice_dos",
            "curve_id": "cmp-base",
            "title": "基准",
            "source_title": "基准",
            "label": "基准",
            "xlabel": "Delay (fs)",
            "x_data": x_values.tolist(),
            "y_data": (np.arange(4.0) + 1.0).tolist(),
        }
        overlay = dict(
            base,
            curve_id="cmp-overlay",
            title="对比",
            source_title="对比",
            label="对比",
            y_data=(np.arange(4.0) + 2.0).tolist(),
        )
        spec = AnalysisPageSpec(
            page_id=self.window._make_page_id(),
            title=self.window._make_unique_page_title("DOS 叠加比较"),
            page_kind="curve_comparison_1d",
            source_module="data_process",
            params={
                "comparison_kind": "slice_dos",
                "x_match_policy": "shared",
                "base_curve": base,
                "overlay_curves": [overlay],
            },
        )
        self.window._add_page_inactive_to_active_session(spec)
        self.assertEqual(
            self.window.source_manager.owner_of(spec.page_id),
            self.window.source_manager.active_id,
        )
        return spec

    def _erase_whole_curve(self, page_id):
        """给单曲线 EDC 页叠加一条覆盖全曲线的置空框选。"""
        spec = self.window.left_workspace.page_by_id(page_id)
        self.assertIsNotNone(spec)
        curve = spec.params["base_curve"]
        x_values = np.asarray(curve["x_data"], dtype=np.float64)
        y_values = np.asarray(curve["y_data"], dtype=np.float64)
        self.assertTrue(np.isfinite(y_values).any())
        region = CropSelection(
            "1d",
            ("E", "I"),
            (
                float(x_values.min()) - 1.0,
                float(x_values.max()) + 1.0,
                float(np.nanmin(y_values)) - 1.0,
                float(np.nanmax(y_values)) + 1.0,
            ),
            operation="erase",
        )
        spec.params["crop_regions"] = [region.to_dict()]
        return spec

    # ------------------------------------------------------------------ 断言
    @contextlib.contextmanager
    def _no_dialogs(self):
        """把任何消息框／文件框都变成失败：定向导出必须全程无弹窗。"""

        def fail(*args, **kwargs):
            raise AssertionError("定向 1D 导出不得触发消息框或文件对话框")

        dialog = SimpleNamespace(
            getSaveFileName=fail,
            getOpenFileName=fail,
            getExistingDirectory=fail,
        )
        with patch.object(type(self.window), "_show_message", side_effect=fail), patch(
            "bandscope.app.refactored_app.QFileDialog", dialog
        ):
            yield

    def _export(self, **kwargs):
        outcome = export_1d_result(self.window, Result1DExportRequest(**kwargs))
        payload = outcome.to_dict()
        # 契约：成功与失败结果都必须能直接 json.dumps()。
        json.dumps(payload)
        return outcome, payload

    def _failure(self, expected_code, **kwargs):
        before = set(os.listdir(self.out))
        outcome, payload = self._export(**kwargs)
        self.assertFalse(outcome.ok)
        self.assertEqual(outcome.error_code, expected_code, outcome.error_message)
        self.assertTrue(outcome.error_message)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error_code"], expected_code)
        self.assertFalse(os.path.exists(kwargs["output_path"]))
        self.assertEqual(set(os.listdir(self.out)), before)
        return outcome

    def _front_snapshot(self):
        workspace = self.window.left_workspace
        manager = self.window.source_manager
        active = manager.active()
        return {
            "focus": QApplication.focusWidget(),
            "window_focus": self.window.focusWidget(),
            "active_id": manager.active_id,
            "current_page": workspace.current_page_id,
            "titles": list(workspace.page_tree.entry_titles()),
            "views": list(workspace.view_grid.view_ids()),
            "target": active.target_page_id if active is not None else None,
            "pages": set(workspace.page_specs),
            "context": self.window.current_render_context,
            "rotation": float(self.window.rotation_angle),
        }

    def _assert_front_unchanged(self, front):
        workspace = self.window.left_workspace
        self.assertIs(QApplication.focusWidget(), front["focus"])
        # 窗口级焦点同样不能变：导出过程不得把焦点抢到别的控件。
        self.assertIsNotNone(front["window_focus"])
        self.assertIs(self.window.focusWidget(), front["window_focus"])
        self.assertEqual(self.window.source_manager.active_id, front["active_id"])
        self.assertEqual(workspace.current_page_id, front["current_page"])
        self.assertEqual(list(workspace.page_tree.entry_titles()), front["titles"])
        self.assertEqual(list(workspace.view_grid.view_ids()), front["views"])
        active = self.window.source_manager.active()
        self.assertEqual(
            active.target_page_id if active is not None else None, front["target"]
        )
        self.assertEqual(set(workspace.page_specs), front["pages"])
        self.assertIs(self.window.current_render_context, front["context"])
        self.assertEqual(float(self.window.rotation_angle), front["rotation"])

    def _curve_summary(self, outcome):
        self.assertIsNotNone(outcome.model_summary)
        curves = outcome.model_summary["curves"]
        self.assertEqual(len(curves), 1)
        return curves[0]


class BackgroundSourceExportTests(_ExportFixture):
    def test_background_data_and_figure_exports_keep_foreground(self):
        first_id, first_home, second_id, _ = self._prepare_two_sources()
        first_session = self.window.source_manager.get(first_id)
        first_target = first_session.target_page_id
        first_pages_before = {
            spec.page_id for spec in first_session.state["workspace"]["pages"]
        }
        self._give_front_focus()
        front = self._front_snapshot()

        with self._no_dialogs():
            single = self._background_edc(first_id, first_home.page_id, [_left_box()])
            multi = self._background_edc(
                first_id, first_home.page_id, [_left_box(), _right_box()]
            )
            single_spec = self._session_page(first_id, single.result_page_id)
            multi_spec = self._session_page(first_id, multi.result_page_id)
            self.assertEqual(single_spec.page_kind, "edc_curve")
            self.assertEqual(multi_spec.page_kind, "curve_comparison_1d")
            # 甲源冻结的坐标来源是索引 E 轴，不被乙源的 eV 元数据覆盖。
            self.assertEqual(single_spec.params["source_coord_sources"]["E"], "index")
            self.assertIsNone(single_spec.params["source_coord_units"]["E"])

            npz_path = self.out / "single.npz"
            npz_outcome, _ = self._export(
                page_id=single.result_page_id,
                output_path=str(npz_path),
                kind="data",
                fmt="npz",
            )
            mat_path = self.out / "single.mat"
            mat_outcome, _ = self._export(
                page_id=single.result_page_id,
                output_path=str(mat_path),
                kind="data",
                fmt="mat",
            )
            csv_path = self.out / "single.csv"
            csv_outcome, _ = self._export(
                page_id=single.result_page_id,
                output_path=str(csv_path),
                kind="data",
                fmt="csv",
            )
            multi_npz_path = self.out / "multi.npz"
            multi_npz_outcome, _ = self._export(
                page_id=multi.result_page_id,
                output_path=str(multi_npz_path),
                kind="data",
                fmt="npz",
            )
            multi_mat_path = self.out / "multi.mat"
            multi_mat_outcome, _ = self._export(
                page_id=multi.result_page_id,
                output_path=str(multi_mat_path),
                kind="data",
                fmt="mat",
            )
            png_path = self.out / "single.png"
            png_outcome, _ = self._export(
                page_id=single.result_page_id,
                output_path=str(png_path),
                kind="figure",
                fmt="png",
            )
            pdf_path = self.out / "single.pdf"
            pdf_outcome, _ = self._export(
                page_id=single.result_page_id,
                output_path=str(pdf_path),
                kind="figure",
                fmt="pdf",
            )

        # ---- 成功结果的结构化字段与 JSON 摘要
        for outcome in (
            npz_outcome,
            mat_outcome,
            csv_outcome,
            multi_npz_outcome,
            multi_mat_outcome,
        ):
            self.assertTrue(outcome.ok, outcome.error_message)
            self.assertFalse(outcome.error_code)
            self.assertEqual(outcome.source_id, first_id)
            self.assertIsNotNone(outcome.model_summary)
            json.dumps(outcome.to_dict())
        for outcome, kind, fmt, path in (
            (npz_outcome, "data", "npz", npz_path),
            (mat_outcome, "data", "mat", mat_path),
            (csv_outcome, "data", "csv", csv_path),
            (multi_npz_outcome, "data", "npz", multi_npz_path),
            (multi_mat_outcome, "data", "mat", multi_mat_path),
            (png_outcome, "figure", "png", png_path),
            (pdf_outcome, "figure", "pdf", pdf_path),
        ):
            self.assertTrue(path.is_file(), str(path))
            self.assertGreater(path.stat().st_size, 0, str(path))
            self.assertEqual(outcome.kind, kind)
            self.assertEqual(outcome.fmt, fmt)
            self.assertEqual(outcome.output_path, str(path))
        self.assertEqual(npz_outcome.page_kind, "edc_curve")
        self.assertEqual(multi_npz_outcome.page_kind, "curve_comparison_1d")
        self.assertEqual(npz_outcome.model_summary["xlabel"], INDEX_E_LABEL)
        self.assertNotEqual(npz_outcome.model_summary["xlabel"], EV_E_LABEL)
        self.assertEqual(multi_npz_outcome.model_summary["export_layout"], "indexed")
        self.assertFalse(multi_npz_outcome.model_summary["allow_tabular"])
        self.assertIsNotNone(png_outcome.model_summary)
        self.assertEqual(png_outcome.model_summary["xlabel"], INDEX_E_LABEL)

        # ---- 数据文件内容：坐标键、逐点数值、冻结元数据
        npz_data = dict(np.load(npz_path))
        self.assertIn("E", npz_data)
        self.assertIn("intensity", npz_data)
        for key in (
            "index_bounds",
            "kx_range",
            "ky_range",
            "energy_range",
            "source_t_indices",
            "source_rotation_angle",
            "data_scope_id",
        ):
            self.assertIn(key, npz_data, key)
        summary_curve = self._curve_summary(npz_outcome)
        self.assertEqual(summary_curve["point_count"], npz_data["E"].size)
        self.assertEqual(
            summary_curve["finite_count"],
            int(np.isfinite(npz_data["intensity"]).sum()),
        )
        np.testing.assert_allclose(
            [npz_data["E"].min(), npz_data["E"].max()],
            summary_curve["x_range"],
            rtol=0,
            atol=0,
        )
        np.testing.assert_allclose(
            [npz_data["intensity"].min(), npz_data["intensity"].max()],
            summary_curve["y_range"],
            rtol=0,
            atol=0,
        )
        self.assertEqual(
            np.asarray(npz_data["index_bounds"]).tolist(),
            list(single_spec.params["curve_metadata"][0]["index_bounds"]),
        )

        mat_data = loadmat(str(mat_path))
        np.testing.assert_array_equal(np.asarray(mat_data["E"]).ravel(), npz_data["E"])
        np.testing.assert_array_equal(
            np.asarray(mat_data["intensity"]).ravel(), npz_data["intensity"]
        )

        csv_lines = csv_path.read_text(encoding="utf-8").splitlines()
        self.assertEqual(csv_lines[0], "E,intensity")
        self.assertEqual(len(csv_lines), 1 + npz_data["E"].size)
        first_x, first_y = csv_lines[1].split(",")
        self.assertAlmostEqual(float(first_x), float(npz_data["E"][0]), places=6)
        np.testing.assert_allclose(
            float(first_y), float(npz_data["intensity"][0]), rtol=1e-6, atol=0
        )

        multi_data = dict(np.load(multi_npz_path))
        for key in ("E_1", "intensity_1", "E_2", "intensity_2", "index_bounds_1"):
            self.assertIn(key, multi_data, key)
        self.assertEqual(multi_data["E_1"].size, multi_data["E_2"].size)

        self.assertEqual(
            png_path.read_bytes()[:8], bytes.fromhex("89504e470d0a1a0a")
        )
        self.assertEqual(pdf_path.read_bytes()[:4], b"%PDF")

        # ---- 前台始终停在乙源原活动页，甲源只多了两个后台结果页
        self._assert_front_unchanged(front)
        self.assertEqual(self.window.source_manager.active_id, second_id)
        self.assertEqual(first_session.target_page_id, first_target)
        self.assertEqual(
            {
                spec.page_id for spec in first_session.state["workspace"]["pages"]
            }
            - first_pages_before,
            {single.result_page_id, multi.result_page_id},
        )
        for page_id in (single.result_page_id, multi.result_page_id):
            self.assertEqual(self.window.source_manager.owner_of(page_id), first_id)
            self.assertNotIn(page_id, self.window.left_workspace.page_specs)

    def test_background_export_matches_foreground_desktop_export(self):
        first_id, first_home, second_id, _ = self._prepare_two_sources()
        self._give_front_focus()
        front = self._front_snapshot()

        with self._no_dialogs():
            single = self._background_edc(first_id, first_home.page_id, [_left_box()])
            background_path = self.out / "background.npz"
            background, _ = self._export(
                page_id=single.result_page_id,
                output_path=str(background_path),
                kind="data",
                fmt="npz",
            )
        self.assertTrue(background.ok, background.error_message)
        self.assertEqual(self.window.source_manager.active_id, second_id)
        self._assert_front_unchanged(front)

        # ---- 切回甲源前台展示同一页，走桌面导出路径
        self.assertTrue(self.window.activate_source(first_id))
        self.app.processEvents()
        self._activate(single.result_page_id)
        page = self.window.left_workspace.page_by_id(single.result_page_id)
        self.assertIsNotNone(page)
        self.assertEqual(self.window.source_manager.active_id, first_id)
        self.assertEqual(
            self.window.left_workspace.current_page_id, single.result_page_id
        )

        desktop_path = self.out / "desktop.npz"
        self.window._choose_export_path = lambda title, default_name: str(desktop_path)
        models = []
        build_payload = refactored_app.build_1d_data_export_payload

        def spy(model):
            models.append(model)
            return build_payload(model)

        with self._no_dialogs(), patch.object(
            refactored_app, "build_1d_data_export_payload", spy
        ):
            self.window.export_current_result()

        self.assertTrue(desktop_path.is_file())
        self.assertEqual(len(models), 1)
        self.assertEqual(self.window.__dict__.get("_export_primary_x_key"), "E")

        # ---- 坐标标签、范围、逐点数值与元数据完全一致
        desktop_summary = json.loads(json.dumps(models[0].to_summary_dict()))
        self.assertEqual(
            desktop_summary, json.loads(json.dumps(background.model_summary))
        )
        self.assertEqual(desktop_summary["xlabel"], INDEX_E_LABEL)

        background_data = dict(np.load(background_path))
        desktop_data = dict(np.load(desktop_path))
        self.assertEqual(set(background_data), set(desktop_data))
        for key in background_data:
            np.testing.assert_array_equal(
                background_data[key], desktop_data[key], err_msg=key
            )
        np.testing.assert_array_equal(background_data["E"], desktop_data["E"])
        np.testing.assert_array_equal(
            background_data["intensity"], desktop_data["intensity"]
        )


class SameSourceAndFrozenSnapshotTests(_ExportFixture):
    def test_same_source_non_current_page_export_from_home(self):
        first_id = self._load(self.first_path)
        home = self.window.left_workspace.current_spec()
        self._set_e_axis_metadata("index", None)
        self._set_range(home, 0, 1)

        with self._no_dialogs():
            outcome = self._background_edc(first_id, home.page_id, [_left_box()])
        page = self.window.left_workspace.page_by_id(outcome.result_page_id)
        self.assertIsNotNone(page)
        self.assertEqual(page.page_kind, "edc_curve")
        self.assertEqual(page.source_page_id, home.page_id)
        self.assertEqual(self.window.left_workspace.current_page_id, home.page_id)

        self._give_front_focus()
        front = self._front_snapshot()
        path = self.out / "same_source.npz"
        with self._no_dialogs():
            exported, _ = self._export(
                page_id=outcome.result_page_id,
                output_path=str(path),
                kind="data",
                fmt="npz",
            )
        self.assertTrue(exported.ok, exported.error_message)
        self.assertEqual(exported.source_id, first_id)
        self.assertEqual(exported.page_id, outcome.result_page_id)
        self.assertEqual(exported.model_summary["xlabel"], INDEX_E_LABEL)
        self.assertNotEqual(exported.model_summary["xlabel"], EV_E_LABEL)
        self.assertTrue(path.is_file())
        # 定向导出没有把当前页从主页挪走。
        self._assert_front_unchanged(front)
        self.assertEqual(self.window.left_workspace.current_page_id, home.page_id)
        self.assertEqual(self.window.source_manager.active_id, first_id)

    def test_frozen_edc_and_log_snapshots_export_after_source_data_cleared(self):
        first_id = self._load(self.first_path)
        home = self.window.left_workspace.current_spec()
        self._set_e_axis_metadata("index", None)
        self._set_range(home, 0, 1)

        with self._no_dialogs():
            edc = self._background_edc(first_id, home.page_id, [_left_box()])
        edc_spec = self.window.left_workspace.page_by_id(edc.result_page_id)
        self.assertIsNotNone(edc_spec)
        self.assertEqual(edc_spec.params["source_coord_sources"]["E"], "index")
        self.assertIsNone(edc_spec.params["source_coord_units"]["E"])

        # 前台切到该 EDC 页建对数页（桌面入口），再回到主页停驻。
        pages_before = set(self.window.left_workspace.page_specs)
        self._activate(edc.result_page_id)
        with self._no_dialogs():
            self.assertTrue(
                self.window._apply_log_to_current_curves(show_message=False)
            )
        new_pages = set(self.window.left_workspace.page_specs) - pages_before
        self.assertEqual(len(new_pages), 1)
        log_id = new_pages.pop()
        log_spec = self.window.left_workspace.page_by_id(log_id)
        self.assertIsNotNone(log_spec)
        self.assertEqual(log_spec.page_kind, "log_curve")
        self.assertEqual(log_spec.params["source_coord_sources"]["E"], "index")
        self._activate(home.page_id)
        self.assertEqual(self.window.left_workspace.current_page_id, home.page_id)

        edc_before_path = self.out / "edc_before.npz"
        log_before_path = self.out / "log_before.npz"
        with self._no_dialogs():
            edc_before, _ = self._export(
                page_id=edc.result_page_id,
                output_path=str(edc_before_path),
                kind="data",
                fmt="npz",
            )
            log_before, _ = self._export(
                page_id=log_id,
                output_path=str(log_before_path),
                kind="data",
                fmt="npz",
            )
        self.assertTrue(edc_before.ok, edc_before.error_message)
        self.assertTrue(log_before.ok, log_before.error_message)
        self.assertEqual(edc_before.model_summary["xlabel"], INDEX_E_LABEL)
        self.assertEqual(log_before.model_summary["xlabel"], INDEX_E_LABEL)

        edc_values = dict(np.load(edc_before_path))
        log_values = dict(np.load(log_before_path))
        edc_x_key, edc_y_key = _series_keys(edc_values)
        log_x_key, log_y_key = _series_keys(log_values)
        # 单条 EDC 取对数后仍是 EDC 曲线族的索引布局（E_1/intensity_1）。
        self.assertEqual(log_before.model_summary["export_layout"], "indexed")
        np.testing.assert_allclose(
            log_values[log_y_key],
            np.log10(edc_values[edc_y_key]),
            rtol=1e-12,
            atol=0,
        )

        # 当前活动源的坐标元数据换成 eV、并清空已加载的数据：冻结页不得借用它。
        self.assertEqual(log_spec.params["source_coord_units"]["E"], None)
        self._set_e_axis_metadata("file", "eV")
        # 若实现借用当前源元数据，标签会变成 E (eV)；冻结页必须仍输出 E (index)。
        self.assertEqual(self.window.core.coord_sources["E"], "file")
        self.assertEqual(self.window.core.coord_units["E"], "eV")
        saved = {
            name: self.window.__dict__.get(name)
            for name in (
                "original_raw_data",
                "original_coords",
                "base_raw_data",
                "base_coords",
            )
        }
        saved_core_data = self.window.core.raw_data
        try:
            for name in saved:
                setattr(self.window, name, None)
            self.window.core.raw_data = None
            self._refresh()
            # 对照：数据清空后动态重算确实已不可用，导出只能走冻结快照。
            self.assertIsNone(self.window._compute_render_context(home))
            self.assertIsNone(self.window._recompute_edc_time_curves(edc_spec))
            self.assertIsNone(self.window._recompute_edc_time_curves(log_spec))

            edc_offline_path = self.out / "edc_offline.npz"
            log_offline_path = self.out / "log_offline.npz"
            offline_png = self.out / "edc_offline.png"
            with self._no_dialogs():
                edc_offline, _ = self._export(
                    page_id=edc.result_page_id,
                    output_path=str(edc_offline_path),
                    kind="data",
                    fmt="npz",
                )
                log_offline, _ = self._export(
                    page_id=log_id,
                    output_path=str(log_offline_path),
                    kind="data",
                    fmt="npz",
                )
                figure_offline, _ = self._export(
                    page_id=edc.result_page_id,
                    output_path=str(offline_png),
                    kind="figure",
                    fmt="png",
                )

            for outcome in (edc_offline, log_offline):
                self.assertTrue(outcome.ok, outcome.error_message)
                # 坐标标签来自该页冻结的 source_coord_sources，不是当前源。
                self.assertEqual(outcome.model_summary["xlabel"], INDEX_E_LABEL)
                self.assertNotEqual(outcome.model_summary["xlabel"], EV_E_LABEL)
            self.assertTrue(figure_offline.ok, figure_offline.error_message)
            self.assertEqual(figure_offline.model_summary["xlabel"], INDEX_E_LABEL)
            self.assertTrue(offline_png.is_file())

            # 离线快照与在线导出逐点一致：冻结值就是页面保存的那一份。
            offline_edc_values = dict(np.load(edc_offline_path))
            offline_log_values = dict(np.load(log_offline_path))
            for offline, live, keys in (
                (offline_edc_values, edc_values, (edc_x_key, edc_y_key)),
                (offline_log_values, log_values, (log_x_key, log_y_key)),
            ):
                for key in keys:
                    np.testing.assert_array_equal(
                        offline[key], live[key], err_msg=key
                    )
        finally:
            for name, value in saved.items():
                setattr(self.window, name, value)
            self.window.core.raw_data = saved_core_data
            self._set_e_axis_metadata("index", None)


class ErrorPathTests(_ExportFixture):
    def test_error_codes_are_stable_strings(self):
        self.assertEqual(SOURCE_NOT_FOUND, "source_not_found")
        self.assertEqual(SOURCE_CLOSING, "source_closing")
        self.assertEqual(PAGE_NOT_FOUND, "page_not_found")
        self.assertEqual(SOURCE_PAGE_MISMATCH, "source_page_mismatch")
        self.assertEqual(UNSUPPORTED_PAGE_KIND, "unsupported_page_kind")
        self.assertEqual(UNSUPPORTED_FORMAT, "unsupported_format")
        self.assertEqual(EMPTY_RESULT, "empty_result")
        self.assertEqual(EXPORT_NOT_ALLOWED, "export_not_allowed")
        self.assertEqual(SOURCE_UNAVAILABLE, "source_unavailable")
        self.assertEqual(RENDER_FAILED, "render_failed")
        self.assertEqual(IO_ERROR, "io_error")

    def test_target_and_page_errors_report_stable_codes(self):
        first_id = self._load(self.first_path)
        home = self.window.left_workspace.current_spec()
        self._set_range(home, 0, 1)
        with self._no_dialogs():
            single = self._background_edc(first_id, home.page_id, [_left_box()])
            multi = self._background_edc(
                first_id, home.page_id, [_left_box(), _right_box()]
            )
        axis = self._add_axis_page(home, 2)
        comparison = self._add_slice_dos_comparison_page()
        self._erase_whole_curve(single.result_page_id)

        second_id = self._load(self.second_path)
        self.assertNotEqual(second_id, first_id)

        with self._no_dialogs():
            # 归属冲突：乙源 + 甲源页面。
            self._failure(
                SOURCE_PAGE_MISMATCH,
                source_id=second_id,
                page_id=multi.result_page_id,
                output_path=str(self.out / "mismatch.npz"),
            )
            # 页面不存在／数据源不存在。
            self._failure(
                PAGE_NOT_FOUND,
                page_id="no-such-page",
                output_path=str(self.out / "missing.npz"),
            )
            self._failure(
                SOURCE_NOT_FOUND,
                source_id="no-such-source",
                output_path=str(self.out / "missing-source.npz"),
            )
            # 正在关闭的源。
            self.window.source_manager.mark_closing(first_id)
            try:
                self._failure(
                    SOURCE_CLOSING,
                    source_id=first_id,
                    page_id=multi.result_page_id,
                    output_path=str(self.out / "closing.npz"),
                )
            finally:
                self.window.source_manager.unmark_closing(first_id)
            # 非 1D 页型：三维主页与二维轴积分页。
            self._failure(
                UNSUPPORTED_PAGE_KIND,
                page_id=home.page_id,
                output_path=str(self.out / "home.npz"),
            )
            self._failure(
                UNSUPPORTED_PAGE_KIND,
                page_id=axis.page_id,
                output_path=str(self.out / "axis.npz"),
            )
            self._failure(
                UNSUPPORTED_PAGE_KIND,
                source_id=first_id,
                page_id=home.page_id,
                output_path=str(self.out / "home_again.npz"),
            )
            # 多曲线页不支持文本／表格导出。
            self._failure(
                UNSUPPORTED_FORMAT,
                page_id=multi.result_page_id,
                output_path=str(self.out / "multi.csv"),
            )
            self._failure(
                UNSUPPORTED_FORMAT,
                page_id=multi.result_page_id,
                output_path=str(self.out / "multi.txt"),
            )
            # 非 EDC 的普通叠加比较页不支持数据导出。
            self._failure(
                EXPORT_NOT_ALLOWED,
                page_id=comparison.page_id,
                output_path=str(self.out / "comparison.npz"),
            )
            # 裁剪置空页。
            self._failure(
                EMPTY_RESULT,
                page_id=single.result_page_id,
                output_path=str(self.out / "empty.npz"),
            )
            # 关闭数据源后页面一并消失：定向导出如实报错，不写残缺文件。
            self.assertTrue(self.window.close_source(first_id))
            self.assertEqual(self.window.source_manager.active_id, second_id)
            self._failure(
                PAGE_NOT_FOUND,
                page_id=multi.result_page_id,
                output_path=str(self.out / "closed-page.npz"),
            )
            self._failure(
                SOURCE_NOT_FOUND,
                source_id=first_id,
                output_path=str(self.out / "closed-source.npz"),
            )

        # 全程没有改动前台数据源。
        self.assertEqual(self.window.source_manager.active_id, second_id)


if __name__ == "__main__":
    unittest.main()
