# -*- coding: utf-8 -*-
"""阶段 4A 宿主侧：插件曲线组与二维结果页的登记、预览与导出。

同一份合成输入生成原曲线、拟合曲线、残差三条曲线的曲线组，以及一张扣背景后的
二维图：登记后页面编号与种类正确、不切换当前页；来源页所在的非活动数据源登记回
它自己的页面树；页面上下文逐点等于输入；CSV 与出版图与输入一致；Agent 的
describe_page / observe_plot / export_1d / export_map 都能用。测试只用合成数据，
不读实验文件，也不改任何源码。
"""
import csv
import os
import tempfile
import time
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
from PyQt5.QtWidgets import QApplication

from bandscope.app.agent_operations import AgentSession
from bandscope.app.plugin_result_pages import (
    CURVES_PAGE_KIND,
    MAP_PAGE_KIND,
    normalize_curves,
    normalize_map,
)
from bandscope.app.result_export_operations import (
    UNSUPPORTED_PAGE_KIND,
    MapExportRequest,
    export_map_result,
)
from tests.support.view_recipe import control_window, synthetic_npz

#: 同一份合成输入：原曲线、拟合曲线、残差（第 4 点声明为缺失）。
X_VALUES = np.linspace(-1.0, 1.0, 7)
ORIGINAL = np.cos(2.0 * X_VALUES)
FIT = 0.8 * ORIGINAL + 0.1
RESIDUAL = ORIGINAL - FIT
RESIDUAL[3] = np.nan
#: 扣背景后的二维图：x 升序、y 降序，单元格 (1, 2) 声明为缺失。
MAP_X = np.array([-0.6, -0.1, 0.4])
MAP_Y = np.array([2.0, 1.0, 0.0, -1.0])
MAP_DATA = np.array(
    [[1.0, 2.0, 3.0, 4.0],
     [5.0, np.nan, 7.0, 8.0],
     [9.0, 10.0, 11.0, 12.0]]
)
ANALYSIS = {
    "plugin_id": "subtract_background",
    "plugin_version": 2,
    "title": "背景扣除",
    "run_id": "run-1",
}


def curves_params():
    return {
        "plugin_analysis": dict(ANALYSIS),
        "curves": {
            "xlabel": "Energy (eV)",
            "ylabel": "强度（counts）",
            "series": [
                {"label": "原曲线", "x_data": X_VALUES.tolist(), "y_data": ORIGINAL.tolist()},
                {"label": "拟合曲线", "x_data": X_VALUES.tolist(), "y_data": FIT.tolist()},
                {"label": "残差", "x_data": X_VALUES.tolist(), "y_data": RESIDUAL.tolist()},
            ],
        },
    }


def map_params():
    return {
        "plugin_analysis": dict(ANALYSIS),
        "map": {
            "x": MAP_X.tolist(),
            "y": MAP_Y.tolist(),
            "data": MAP_DATA.tolist(),
            "xlabel": "动量 k (1/Å)",
            "ylabel": "能量 E (eV)",
            "value_label": "扣背景强度",
            "value_unit": "counts",
            "x_unit": "1/Å",
            "y_unit": "eV",
        },
    }


def _read_columns(path):
    with open(path, "r", encoding="utf-8", newline="") as handle:
        rows = list(csv.reader(handle))
    header = rows[0]
    table = np.array([[float(cell) for cell in row] for row in rows[1:]], dtype=np.float64)
    return header, table


class PluginResultPages(unittest.TestCase):
    """真实主窗口 + 两份合成数据源；不依赖 GPU 画布与用户设置。"""

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.out = self.root / "out"
        self.out.mkdir()
        self.window = control_window()
        self.addCleanup(self.temp.cleanup)
        self.addCleanup(self._settle_background_readers)
        self.addCleanup(self.window.close)
        self.first = self._load("alpha.npz", seed=41)
        self.first_page = self.window.left_workspace.current_spec().page_id
        self.second = self._load("beta.npz", seed=42)
        self.second_page = self.window.left_workspace.current_spec().page_id

    # ------------------------------------------------------------------ 构造
    def _load(self, name, seed):
        path = self.root / name
        synthetic_npz(path, seed=seed)
        self.assertTrue(self.window.load_data(str(path)))
        identity = self.window.core.source_identity
        if identity is not None and identity.future is not None:
            identity.future.result(timeout=30)
        return self.window.source_manager.active_id

    def _settle_background_readers(self):
        deadline = time.monotonic() + 2.0
        pending = []
        for session in list(self.window.source_manager):
            core = (session.state or {}).get("core")
            identity = getattr(core, "source_identity", None)
            if identity is not None:
                pending.append(identity.future)
        for future in pending:
            try:
                future.result(timeout=max(0.0, deadline - time.monotonic()))
            except Exception:
                pass
        time.sleep(0.05)

    def _register(self, *, source_page_id=None, source_id=None, curves=True):
        params = curves_params() if curves else map_params()
        common = dict(
            title="背景扣除结果",
            source_page_id=source_page_id or self.window.left_workspace.home_page_id,
            source_title="来源页",
            data_scope_id=self.window.FULL_SCOPE_ID,
            params=params,
        )
        method = self.window.add_plugin_curves_page if curves else self.window.add_plugin_map_page
        return method(**common)

    def _session(self, sources=None):
        return AgentSession(
            self.window, sources or [self.first, self.second], self.out,
            mode="always", approve_image=lambda png, meta: True,
        )

    # --------------------------------------------------------------- 登记
    def test_registers_both_kinds_without_switching(self):
        window = self.window
        home = window.left_workspace.home_page_id
        focus = window.left_workspace.current_spec().page_id
        before = len(window.left_workspace.page_specs)

        curves = window.add_plugin_curves_page(
            title="曲线组", source_page_id=home, source_title="来源页",
            data_scope_id=window.FULL_SCOPE_ID, params=curves_params(),
        )
        mapped = window.add_plugin_map_page(
            title="二维图", source_page_id=home, source_title="来源页",
            data_scope_id=window.FULL_SCOPE_ID, params=map_params(),
        )
        self.assertIsNotNone(curves)
        self.assertIsNotNone(mapped)
        self.assertEqual(curves.page_kind, CURVES_PAGE_KIND)
        self.assertEqual(mapped.page_kind, MAP_PAGE_KIND)
        self.assertNotEqual(curves.page_id, mapped.page_id)
        self.assertEqual(len(window.left_workspace.page_specs), before + 2)
        # 登记不切换当前页。
        self.assertEqual(window.left_workspace.current_spec().page_id, focus)
        # 来源页与数据源归属原样保留。
        for spec in (curves, mapped):
            self.assertEqual(spec.source_page_id, home)
            self.assertEqual(spec.data_scope_id, window.FULL_SCOPE_ID)
            self.assertEqual(spec.source_module, "plugin_analysis")
            self.assertEqual(spec.params["plugin_analysis"], ANALYSIS)
        # 唯一标题：同名的第二张结果页自动去重。
        again = window.add_plugin_curves_page(
            title="曲线组", source_page_id=home, source_title="来源页",
            data_scope_id=window.FULL_SCOPE_ID, params=curves_params(),
        )
        self.assertNotEqual(again.title, curves.title)

    def test_registers_into_owning_workspace(self):
        window = self.window
        # 第二份数据源已在前台；结果属于第一份数据源的来源页。
        session = window.source_manager.get(self.first)
        self.assertFalse(window.source_manager.is_active(self.first))
        focus = window.left_workspace.current_spec().page_id
        before = list(session.page_ids)
        spec = window.add_plugin_curves_page(
            title="后台曲线组", source_page_id=self.first_page, source_title="后台来源",
            data_scope_id=window.FULL_SCOPE_ID, params=curves_params(),
        )
        self.assertIsNotNone(spec)
        self.assertIn(spec.page_id, session.page_ids)
        self.assertEqual(sorted(session.page_ids), sorted(before + [spec.page_id]))
        # 活动数据源与当前页都没被打断。
        self.assertTrue(window.source_manager.is_active(self.second))
        self.assertEqual(window.left_workspace.current_spec().page_id, focus)
        self.assertNotIn(spec.page_id, window.left_workspace.page_specs)

    def test_context_matches_the_snapshot(self):
        window = self.window
        home = window.left_workspace.home_page_id
        curves = window.add_plugin_curves_page(
            title="曲线组", source_page_id=home, source_title="来源页",
            data_scope_id=window.FULL_SCOPE_ID, params=curves_params(),
        )
        mapped = window.add_plugin_map_page(
            title="二维图", source_page_id=home, source_title="来源页",
            data_scope_id=window.FULL_SCOPE_ID, params=map_params(),
        )
        curves_context = window._compute_render_context(curves)
        self.assertEqual(curves_context["view"], "1d_comparison")
        self.assertEqual(curves_context["xlabel"], "Energy (eV)")
        self.assertEqual(curves_context["ylabel"], "强度（counts）")
        series = curves_context["curves"]
        self.assertEqual([item["label"] for item in series], ["原曲线", "拟合曲线", "残差"])
        for item, expected in zip(series, (ORIGINAL, FIT, RESIDUAL)):
            np.testing.assert_array_equal(item["x_data"], X_VALUES)
            np.testing.assert_allclose(item["y_data"], expected, equal_nan=True)

        map_context = window._compute_render_context(mapped)
        self.assertEqual(map_context["view"], "plugin_map")
        np.testing.assert_array_equal(map_context["x"], MAP_X)
        np.testing.assert_array_equal(map_context["y"], MAP_Y)
        np.testing.assert_allclose(map_context["data"], MAP_DATA, equal_nan=True)
        self.assertEqual(map_context["value_label"], "扣背景强度")
        self.assertEqual(map_context["value_unit"], "counts")
        self.assertEqual(map_context["x_unit"], "1/Å")
        self.assertEqual(map_context["y_unit"], "eV")
        # NaN 是声明过的缺失点，不是零。
        self.assertTrue(np.isnan(map_context["data"][1, 1]))
        self.assertTrue(np.isnan(curves_context["curves"][2]["y_data"][3]))

    def test_rejects_invalid_snapshots(self):
        window = self.window
        home = window.left_workspace.home_page_id
        before = len(window.left_workspace.page_specs)

        def curves_with(**overrides):
            params = curves_params()
            params["curves"].update(overrides)
            return params

        bad_series = curves_params()
        bad_series["curves"]["series"][1]["y_data"] = bad_series["curves"]["series"][1]["y_data"][:-1]
        other_axis = curves_params()
        other_axis["curves"]["series"][2]["x_data"] = (X_VALUES + 0.5).tolist()
        descending_ok = curves_params()
        descending_ok["curves"]["series"] = [
            {"label": "原曲线", "x_data": X_VALUES[::-1].tolist(),
             "y_data": ORIGINAL[::-1].tolist()}
        ]
        non_monotonic = curves_params()
        non_monotonic["curves"]["series"] = [
            {"label": "乱序", "x_data": [0.0, 1.0, 1.0, 2.0], "y_data": [1.0, 2.0, 3.0, 4.0]}
        ]
        non_finite = curves_params()
        non_finite["curves"]["series"] = [
            {"label": "非有限", "x_data": [0.0, float("inf"), 2.0], "y_data": [1.0, 2.0, 3.0]}
        ]
        wrong_type = {"curves": "not-a-mapping"}
        empty = curves_with(series=[])

        for params in (bad_series, other_axis, non_monotonic, non_finite, wrong_type, empty):
            self.assertIsNone(window.add_plugin_curves_page(
                title="坏结果", source_page_id=home, source_title="来源页",
                data_scope_id=window.FULL_SCOPE_ID, params=params,
            ))
        # 降序坐标是合法的。
        self.assertIsNotNone(window.add_plugin_curves_page(
            title="降序曲线", source_page_id=home, source_title="来源页",
            data_scope_id=window.FULL_SCOPE_ID, params=descending_ok,
        ))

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
            self.assertIsNone(window.add_plugin_map_page(
                title="坏结果", source_page_id=home, source_title="来源页",
                data_scope_id=window.FULL_SCOPE_ID, params=params,
            ))
        # 被拒的登记没有留下任何页面（只有那条合法的降序曲线）。
        self.assertEqual(len(window.left_workspace.page_specs), before + 1)

    # --------------------------------------------------------------- 导出
    def test_export_curve_group_and_freezes(self):
        window = self.window
        spec = window.add_plugin_curves_page(
            title="曲线组", source_page_id=self.first_page, source_title="来源页",
            data_scope_id=window.FULL_SCOPE_ID, params=curves_params(),
        )
        # 换到另一份数据源：冻结结果仍然可查、可导出。
        self.assertTrue(window.activate_source(self.first))
        session = self._session()
        page = session.call("describe_page", {"source_id": self.first, "page_id": spec.page_id})
        self.assertTrue(page["ok"], page)
        self.assertEqual(page["kind"], CURVES_PAGE_KIND)
        self.assertIn("export_1d", page["actions"])
        self.assertIn("observe_plot", page["actions"])
        self.assertNotIn("export_map", page["actions"])

        target = {"source_id": self.first, "page_id": spec.page_id, "revision": page["revision"]}
        for kind, fmt in (("data", "csv"), ("figure", "pdf")):
            result = session.call("export_1d", dict(
                target, request_id=f"curves-{fmt}", kind=kind, fmt=fmt,
                filename=f"curves.{fmt}",
            ))
            self.assertTrue(result["ok"], result)
            self.assertTrue((self.out / f"curves.{fmt}").is_file())
        header, table = _read_columns(self.out / "curves.csv")
        # 能量轴的导出键沿用宿主的 E 约定；轴名仍按快照声明（Energy (eV)）。
        self.assertEqual(header[:4], ["E", "原曲线", "拟合曲线", "残差"])
        self.assertEqual(table.shape, (X_VALUES.size, 4))
        np.testing.assert_array_equal(table[:, 0], X_VALUES)
        np.testing.assert_allclose(table[:, 1], ORIGINAL)
        np.testing.assert_allclose(table[:, 2], FIT)
        np.testing.assert_allclose(table[:, 3], RESIDUAL, equal_nan=True)
        self.assertTrue((self.out / "curves.pdf").read_bytes().startswith(b"%PDF"))
        self.assertGreater((self.out / "curves.pdf").stat().st_size, 1000)

    def test_export_map_and_rejects_one_d(self):
        window = self.window
        mapped = window.add_plugin_map_page(
            title="二维图", source_page_id=self.first_page, source_title="来源页",
            data_scope_id=window.FULL_SCOPE_ID, params=map_params(),
        )
        curves = window.add_plugin_curves_page(
            title="曲线组", source_page_id=self.first_page, source_title="来源页",
            data_scope_id=window.FULL_SCOPE_ID, params=curves_params(),
        )
        self.assertTrue(window.activate_source(self.first))
        session = self._session()
        page = session.call("describe_page", {"source_id": self.first, "page_id": mapped.page_id})
        self.assertTrue(page["ok"], page)
        self.assertEqual(page["kind"], MAP_PAGE_KIND)
        self.assertIn("export_map", page["actions"])
        self.assertIn("observe_plot", page["actions"])
        self.assertEqual(page["axes"]["X"]["label"], "动量 k (1/Å)")
        self.assertEqual(page["axes"]["value"]["unit"], "counts")

        target = {"source_id": self.first, "page_id": mapped.page_id, "revision": page["revision"]}
        for kind, fmt in (("data", "csv"), ("figure", "pdf")):
            result = session.call("export_map", dict(
                target, request_id=f"map-{fmt}", kind=kind, fmt=fmt, filename=f"map.{fmt}",
            ))
            self.assertTrue(result["ok"], result)
            self.assertTrue((self.out / f"map.{fmt}").is_file())
        header, table = _read_columns(self.out / "map.csv")
        self.assertEqual(len(header), MAP_Y.size + 1)
        np.testing.assert_allclose([float(cell) for cell in header[1:]], MAP_Y)
        np.testing.assert_array_equal(table[:, 0], MAP_X)
        np.testing.assert_allclose(table[:, 1:], MAP_DATA, equal_nan=True)
        self.assertTrue((self.out / "map.pdf").read_bytes().startswith(b"%PDF"))
        self.assertGreater((self.out / "map.pdf").stat().st_size, 1000)

        # export_map 只适用于二维页；一维页返回稳定错误码。
        one_d = session.call("describe_page",
                             {"source_id": self.first, "page_id": curves.page_id})
        refused = session.call("export_map", dict(
            source_id=self.first, page_id=curves.page_id, revision=one_d["revision"],
            request_id="map-on-curves", kind="data", fmt="csv", filename="nope.csv",
        ))
        self.assertEqual(refused["error_code"], "unsupported_page_kind")
        self.assertFalse((self.out / "nope.csv").exists())
        # 无弹窗入口对一维页同样拒绝。
        outcome = export_map_result(window, MapExportRequest(
            source_id=self.first, page_id=curves.page_id,
            output_path=str(self.out / "direct.csv"), kind="data", fmt="csv",
        ))
        self.assertFalse(outcome.ok)
        self.assertEqual(outcome.error_code, UNSUPPORTED_PAGE_KIND)

    def test_observe_plot_renders_both_kinds(self):
        window = self.window
        curves = window.add_plugin_curves_page(
            title="曲线组", source_page_id=self.first_page, source_title="来源页",
            data_scope_id=window.FULL_SCOPE_ID, params=curves_params(),
        )
        mapped = window.add_plugin_map_page(
            title="二维图", source_page_id=self.first_page, source_title="来源页",
            data_scope_id=window.FULL_SCOPE_ID, params=map_params(),
        )
        self.assertTrue(window.activate_source(self.first))
        session = self._session()
        for spec in (curves, mapped):
            page = session.call("describe_page",
                                {"source_id": self.first, "page_id": spec.page_id})
            self.assertTrue(page["ok"], page)
            shot = session.call("observe_plot", {
                "source_id": self.first, "page_id": spec.page_id,
                "revision": page["revision"],
            })
            self.assertTrue(shot["ok"], shot)
            png = session.take_image(shot["image_id"])
            self.assertTrue(png[:4] == bytes((0x89, 0x50, 0x4E, 0x47)))
            self.assertGreater(len(png), 2000)
        self.assertEqual(shot["shape"], [len(MAP_X), len(MAP_Y)])

    def test_normalizers_are_pure(self):
        curves = normalize_curves(curves_params())
        self.assertEqual(curves["curve_count"], 3)
        self.assertEqual(curves["point_count"], X_VALUES.size)
        mapped = normalize_map(map_params())
        self.assertEqual(mapped["point_count"], [len(MAP_X), len(MAP_Y)])
        self.assertEqual(mapped["value_label"], "扣背景强度")
        self.assertIsNone(normalize_map({"map": {"x": [0.0, 1.0], "y": [0.0, 1.0],
                                                 "data": [[1.0, 2.0]]}}))
