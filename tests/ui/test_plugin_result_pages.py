# -*- coding: utf-8 -*-
"""插件曲线组与二维结果页在画布上的显示（离屏验收）。

曲线组按多曲线画出每一条并带自己的标签；二维结果页用自己的坐标轴、轴名与色条，
色条写页面的物理量与单位，不默认写成「强度」。页面是冻结快照：切走数据源再切回来
仍按原数值重画。
"""
import os
import tempfile
import time
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
from PyQt5.QtWidgets import QApplication

from bandscope.app.result_export_operations import (
    EMPTY_RESULT,
    MapExportRequest,
    export_map_result,
)
from bandscope.rendering.refresh_pipeline import RefreshCause, RenderQuality
from tests.support.view_recipe import control_window, synthetic_npz

X_VALUES = np.linspace(-1.0, 1.0, 7)
ORIGINAL = np.cos(2.0 * X_VALUES)
FIT = 0.8 * ORIGINAL + 0.1
RESIDUAL = ORIGINAL - FIT
RESIDUAL[2] = np.nan
MAP_X = np.array([-0.6, -0.1, 0.4])
MAP_Y = np.array([2.0, 1.0, 0.0, -1.0])
MAP_DATA = np.array(
    [[1.0, 2.0, 3.0, 4.0],
     [5.0, np.nan, 7.0, 8.0],
     [9.0, 10.0, 11.0, 12.0]]
)


def curves_params():
    return {
        "plugin_analysis": {"plugin_id": "demo", "title": "背景扣除"},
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


def map_params(data=None):
    return {
        "plugin_analysis": {"plugin_id": "demo", "title": "背景扣除"},
        "map": {
            "x": MAP_X.tolist(),
            "y": MAP_Y.tolist(),
            "data": (MAP_DATA if data is None else data).tolist(),
            "xlabel": "动量 k (1/Å)",
            "ylabel": "能量 E (eV)",
            "value_label": "扣背景强度",
            "value_unit": "counts",
            "x_unit": "1/Å",
            "y_unit": "eV",
        },
    }


class PluginResultPageDisplay(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.window = control_window()
        self.addCleanup(self.temp.cleanup)
        self.addCleanup(self._settle_background_readers)
        self.addCleanup(self.window.close)
        self.first = self._load("alpha.npz", seed=51)
        self.home = self.window.left_workspace.home_page_id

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
        for session in list(self.window.source_manager):
            core = (session.state or {}).get("core")
            identity = getattr(core, "source_identity", None)
            if identity is not None and identity.future is not None:
                try:
                    identity.future.result(timeout=max(0.0, deadline - time.monotonic()))
                except Exception:
                    pass
        time.sleep(0.05)

    def _show(self, page_id):
        self.window.left_workspace.activate_page(page_id)
        self.window._render_active_page(RenderQuality.EXACT, RefreshCause.PAGE_ACTIVATION)
        QApplication.processEvents()

    def test_curve_group_draws_every_curve_with_labels(self):
        spec = self.window.add_plugin_curves_page(
            title="曲线组", source_page_id=self.home, source_title="来源页",
            data_scope_id=self.window.FULL_SCOPE_ID, params=curves_params(),
        )
        self._show(spec.page_id)
        axes = self.window.ax_2d
        self.assertEqual(len(axes.lines), 3)
        self.assertEqual(axes.get_xlabel(), "Energy (eV)")
        self.assertEqual(axes.get_ylabel(), "强度（counts）")
        self.assertEqual(axes.get_title(), "曲线组")
        planned = [line.get_ydata() for line in axes.lines]
        for values, expected in zip(planned, (ORIGINAL, FIT, RESIDUAL)):
            np.testing.assert_allclose(np.asarray(values, dtype=float), expected, equal_nan=True)
        # 每条曲线按自己的标签进图例；第一条不贴比较页的「基准」前缀。
        legend = axes.get_legend()
        self.assertIsNotNone(legend)
        labels = [text.get_text() for text in legend.get_texts()]
        self.assertEqual(labels, ["原曲线", "拟合曲线", "残差"])

    def test_map_draws_its_own_axes_and_colour_bar(self):
        spec = self.window.add_plugin_map_page(
            title="二维图", source_page_id=self.home, source_title="来源页",
            data_scope_id=self.window.FULL_SCOPE_ID, params=map_params(),
        )
        self._show(spec.page_id)
        axes = self.window.ax_2d
        self.assertEqual(axes.get_xlabel(), "动量 k (1/Å)")
        self.assertEqual(axes.get_ylabel(), "能量 E (eV)")
        self.assertEqual(axes.get_title(), "二维图")
        self.assertTrue(axes.collections)
        colorbar = getattr(axes, "_arpes_colorbar", None)
        self.assertIsNotNone(colorbar)
        # Colorbar.set_label 落到色条轴自身的轴名上。
        self.assertEqual(colorbar.ax.get_ylabel(), "扣背景强度（counts）")
        self.assertNotIn("Intensity", colorbar.ax.get_ylabel())
        # 数据方向：x 索引走横轴、y 索引走纵轴，NaN 原样留在网格里。
        mesh = axes.collections[0]
        values = np.asarray(mesh.get_array()).reshape(MAP_DATA.T.shape)
        np.testing.assert_allclose(values, MAP_DATA.T, equal_nan=True)

    def test_frozen_page_redraws_after_switching_source(self):
        spec = self.window.add_plugin_map_page(
            title="二维图", source_page_id=self.home, source_title="来源页",
            data_scope_id=self.window.FULL_SCOPE_ID, params=map_params(),
        )
        self._show(spec.page_id)
        second = self._load("beta.npz", seed=52)
        self.assertNotEqual(second, self.first)
        self.assertTrue(self.window.activate_source(self.first))
        self._show(spec.page_id)
        self.assertEqual(self.window.ax_2d.get_ylabel(), "能量 E (eV)")
        np.testing.assert_allclose(
            np.asarray(self.window.ax_2d.collections[0].get_array()).reshape(MAP_DATA.T.shape),
            MAP_DATA.T, equal_nan=True,
        )

    def test_all_missing_map_renders_empty_and_refuses_figure(self):
        empty = map_params(data=np.full((len(MAP_X), len(MAP_Y)), np.nan))
        spec = self.window.add_plugin_map_page(
            title="全缺失", source_page_id=self.home, source_title="来源页",
            data_scope_id=self.window.FULL_SCOPE_ID, params=empty,
        )
        self.assertIsNotNone(spec)
        self._show(spec.page_id)
        self.assertFalse(self.window.ax_2d.collections)
        outcome = export_map_result(self.window, MapExportRequest(
            source_id=self.first, page_id=spec.page_id,
            output_path=str(self.root / "empty.pdf"), kind="figure", fmt="pdf",
        ))
        self.assertFalse(outcome.ok)
        self.assertEqual(outcome.error_code, EMPTY_RESULT)
        self.assertFalse((self.root / "empty.pdf").exists())
