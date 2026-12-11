# -*- coding: utf-8 -*-
"""1D 结果页三路出口一致性：屏幕画布、出版图与数据文件共用同一份坐标与取值。

页面全部由合成数据经真实宿主计算构造：

* 单框 / 多框选区 EDC（索引 E 轴、降序 E、部分能量点 NaN）；
* EDC 对数页（由宿主真实对数操作生成）；
* Energy DOS 及其对数页（完整域与 ROI 紧凑域）；
* 温度扫描（恰好 2 个扫描点）的 slice_dos；
* 动量轴 plugin_curve；
* 叠加 crop_regions 的裁剪、擦除与裁空页。

每一页对三条出口逐点断言：

* 画面：_render_1d_plot / _render_1d_comparison_plot 之后的 ax_2d；
* 出版图：capture_snapshot -> render_snapshot（默认 render_1d 与
  Figure1DPresentation 的 curve_renderer.render_presentation）；
* 数据文件：export_current_result 原子落盘 .mat / .npz（单曲线再写
  .csv / .txt）后从磁盘回读。

数值导出保持原始坐标排列；屏幕与出版图按升序绘制，E 翻转只改轴方向。
"""
import copy
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
from scipy.io import loadmat
from PyQt5.QtWidgets import QApplication

from bandscope.app.analysis_operations import EdcAnalysisRequest, run_selection_edc
from bandscope.core.axis_interval import AxisInterval
from bandscope.core.crop_model import CropSelection
from bandscope.core.data_scope import ScopedDataVolume
from bandscope.exporting.curve_presentation import Figure1DPresentation
from bandscope.exporting.publication_export import ExportError, capture_snapshot
from bandscope.exporting.publication_models import OutputOptions, resolve_style
from bandscope.exporting.publication_renderers import render_snapshot
from bandscope.ui.result_workspace import AnalysisPageSpec
from tests.support.view_recipe import control_window

#: 合成数据坐标：降序能量轴（E=1 -> -1），与实验习惯一致。
KX = np.linspace(-1.0, 1.0, 6)
KY = np.linspace(-2.0, 2.0, 7)
ENERGY = np.linspace(1.0, -1.0, 8)

#: 单框与第二框：第一框覆盖注入的 NaN 能量通道，第二框完全有限。
SINGLE_BOX = CropSelection(
    "3d", ("X", "Y", "E"), (-1.0, -0.6, -2.0, -1.4, -1.0, 1.0)
)
#: 索引 E 轴的同一框选（E 坐标是 0..7 的索引）。
INDEX_BOX = CropSelection(
    "3d", ("X", "Y", "E"), (-1.0, -0.6, -2.0, -1.4, 0.0, 7.0)
)
SECOND_BOX = CropSelection(
    "3d", ("X", "Y", "E"), (0.2, 1.0, 0.7, 2.0, -1.0, 1.0)
)

#: ROI：X 0..3、Y 0..4、E 2..7（紧凑域 4x5x6）。
ROI_BOUNDS = (0, 3, 0, 4, 2, 7)

EXPORT_SUFFIXES = ("mat", "npz")


# ---------------------------------------------------------------------------
# 合成数据与独立于被测实现的换算
# ---------------------------------------------------------------------------


def write_time_dataset(path):
    """3 帧时间扫描；[0:2, 0:2, 7, :] 整条能量通道缺失（EDC 该点必为 NaN）。"""
    rng = np.random.default_rng(20261211)
    data = (0.5 + rng.random((6, 7, 8, 3))).astype(np.float32)
    data[0:2, 0:2, 7, :] = np.nan
    np.savez(
        path,
        sample=data,
        kx=KX,
        ky=KY,
        E=ENERGY,
        time=np.asarray([-1.0, 0.0, 2.0]),
        axis_order=np.asarray(["X", "Y", "E", "T"]),
        kx_unit=np.asarray(["Å⁻¹"]),
        ky_unit=np.asarray(["Å⁻¹"]),
        E_unit=np.asarray(["eV"]),
    )
    return data


def write_index_dataset(path):
    """E 轴只有索引坐标（文件无 E 与单位），X/Y 仍是物理坐标。"""
    rng = np.random.default_rng(20261212)
    data = (0.4 + rng.random((6, 7, 8, 2))).astype(np.float32)
    data[0:2, 0:2, 0, :] = np.nan
    np.savez(
        path,
        sample=data,
        kx=KX,
        ky=KY,
        time=np.asarray([-1.0, 0.0]),
        axis_order=np.asarray(["X", "Y", "E", "T"]),
        kx_unit=np.asarray(["Å⁻¹"]),
        ky_unit=np.asarray(["Å⁻¹"]),
    )
    return data


def write_temperature_dataset(path):
    """恰好两个扫描点的温度序列（T -> E -> X -> Y 的原始轴序）。"""
    raw = np.arange(2 * 3 * 4 * 5, dtype=np.float32).reshape(2, 3, 4, 5) + 1.0
    np.savez(
        path,
        sample=raw,
        kx=np.arange(4),
        ky=np.arange(5),
        E=np.arange(3),
        temperature=np.asarray([300.0, 100.0]),
        temperature_unit=np.asarray(["K"]),
        axis_order=np.asarray(["T", "E", "X", "Y"]),
    )
    return raw.transpose(2, 3, 1, 0)


def raw_context_curves(context):
    """上下文里的原始坐标排列曲线（数值导出应该写这一份）。"""
    if context["view"] == "1d":
        pairs = [(context["x_data"], context["y_data"])]
    else:
        pairs = [(curve["x_data"], curve["y_data"]) for curve in context["curves"]]
    return [
        (
            np.asarray(x, dtype=np.float64).ravel(),
            np.asarray(y, dtype=np.float64).ravel(),
        )
        for x, y in pairs
    ]


def ascending_pair(x, y):
    """独立于被测实现的升序规则：降序横轴按对翻转。"""
    x = np.asarray(x, dtype=np.float64).ravel()
    y = np.asarray(y, dtype=np.float64).ravel()
    if x.size > 1 and x.size == y.size and float(x[0]) > float(x[-1]):
        x, y = x[::-1], y[::-1]
    return x, y


def display_context_curves(context):
    """屏幕与出版图应该画出的升序曲线。"""
    return [ascending_pair(x, y) for x, y in raw_context_curves(context)]


def axes_curves(axes):
    return [
        (
            np.asarray(line.get_xdata(), dtype=np.float64).ravel(),
            np.asarray(line.get_ydata(), dtype=np.float64).ravel(),
        )
        for line in axes.lines
    ]


def read_export(path):
    """回读 .mat / .npz / .csv / .txt。"""
    path = str(path)
    if path.lower().endswith(".npz"):
        with np.load(path) as archive:
            return {key: np.array(archive[key], copy=True) for key in archive.files}
    if path.lower().endswith((".csv", ".txt")):
        return _read_curve_table(path)
    raw = loadmat(path)
    return {key: value for key, value in raw.items() if not key.startswith("__")}


def _read_curve_table(path):
    """CSV：首行是表头；TXT：表头写成注释行，数据行无表头。"""
    is_csv = str(path).lower().endswith(".csv")
    separator = "," if is_csv else "\t"
    header = None
    rows = []
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        if line.startswith("#"):
            body = line.lstrip("#").strip()
            if "intensity" in body:
                header = [cell.strip() for cell in body.split(separator)]
            continue
        cells = [cell.strip() for cell in line.split(separator)]
        if header is None and not is_csv:
            raise AssertionError(f"TXT 缺少注释表头：{path}")
        if header is None and not any(_is_number(cell) for cell in cells):
            header = cells
            continue
        rows.append([float(cell) if cell else np.nan for cell in cells])
    if header is None:
        raise AssertionError(f"表格缺少表头：{path}")
    return {"header": header, "values": np.asarray(rows, dtype=np.float64)}


def _is_number(text):
    try:
        float(text)
    except (TypeError, ValueError):
        return False
    return True


def column(data, key):
    """按主坐标键取一列数组（.mat 的 (1, N) 与表格都归一为 1D）。"""
    if isinstance(data, dict) and "header" in data and "values" in data:
        index = data["header"].index(key)
        return data["values"][:, index]
    return np.asarray(data[key], dtype=np.float64).reshape(-1)


def log10_curve(values):
    """宿主对数页的语义：只对有限正值取 log10，其余为 NaN。"""
    values = np.asarray(values, dtype=np.float64)
    result = np.full(values.shape, np.nan, dtype=np.float64)
    positive = np.isfinite(values) & (values > 0)
    result[positive] = np.log10(values[positive])
    return result


def text_value(data, key):
    value = data[key]
    if isinstance(value, np.ndarray):
        flat = value.reshape(-1)
        return str(flat[0]) if flat.size else ""
    return str(value)


class _ThreeExitFixture(unittest.TestCase):
    dataset = staticmethod(write_time_dataset)

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.path = self.root / "synthetic.npz"
        self.raw = type(self).dataset(self.path)
        self.window = control_window()
        # 清理顺序（LIFO）：关窗 -> 等后台读者 -> 删临时目录。
        self.addCleanup(self.temp.cleanup)
        self.addCleanup(self._settle_background_readers)
        self.addCleanup(self.window.close)
        self.messages = Mock()
        self.window._show_message = self.messages
        self.window._toast_success = Mock()
        self.assertTrue(self.window.load_data(str(self.path)))
        self._wait_source_identity()

    # ---------------------------------------------------------------- 宿主桥接
    def _settle_background_readers(self):
        deadline = time.monotonic() + 5.0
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

    def _wait_source_identity(self):
        identity = getattr(self.window.core, "source_identity", None)
        if identity is not None and identity.future is not None:
            identity.future.result(timeout=30)

    def _home(self):
        return self.window.left_workspace.home_spec()

    def _activate(self, page_id):
        """切页并显式登记该页上下文（离屏控制窗口不会自动重绘）。"""
        self.window.left_workspace.activate_page(page_id)
        self.app.processEvents()
        self.assertEqual(self.window.left_workspace.current_page_id, page_id)
        spec = self.window.left_workspace.page_by_id(page_id)
        context = self.window._compute_render_context(spec)
        self.window.current_render_context = context
        self.window._render_context_page_id = page_id
        self.window._render_exact_ready = True
        return context

    def _add_and_activate(self, spec):
        self.window.left_workspace.add_page(spec)
        self.app.processEvents()
        self._activate(spec.page_id)
        return spec

    def _selection_edc(self, selections):
        """真实选区 EDC 入口（显式合成框选，不依赖框选控制器）。"""
        self.messages.reset_mock()
        outcome = run_selection_edc(
            self.window,
            EdcAnalysisRequest(
                page_id=self._home().page_id,
                selections=list(selections),
                register=True,
                activate=False,
            ),
        )
        self.assertTrue(outcome.ok, outcome.error_message)
        self.messages.assert_not_called()
        spec = self.window.left_workspace.page_by_id(outcome.result_page_id)
        self.assertIsNotNone(spec)
        return spec, outcome.result

    def _apply_log(self, spec):
        """宿主真实对数页创建：返回新页（已被发布并激活）。"""
        self._activate(spec.page_id)
        before = set(self.window.left_workspace.page_specs)
        self.assertTrue(self.window._apply_log_to_current_curves(show_message=False))
        self.app.processEvents()
        log_spec = self.window.left_workspace.current_spec()
        self.assertIsNotNone(log_spec)
        self.assertNotIn(log_spec.page_id, before)
        self.assertEqual(log_spec.page_kind, self.window.LOG_1D_PAGE_KIND)
        return log_spec

    # ---------------------------------------------------------------- 三路采样
    def _screen_and_publication(self, spec, *, flip=False, presentation=None):
        current = self.window.left_workspace.current_spec()
        if current is None or current.page_id != spec.page_id:
            self.window.left_workspace.activate_page(spec.page_id)
            self.app.processEvents()
        self.assertEqual(self.window.left_workspace.current_page_id, spec.page_id)
        switch = self.window.timeline_bar.switch_flip
        if bool(switch.isChecked()) != bool(flip):
            switch.setChecked(bool(flip))
        context = self.window._compute_render_context(spec)
        self.assertIsNotNone(context, f"页面 {spec.page_id} 没有渲染上下文")
        render_context = self.window._render_context_for_visual_flip(context)
        self.window.current_render_context = context
        self.window._render_context_page_id = spec.page_id
        self.window._render_exact_ready = True

        self.window.ax_2d.clear()
        if context["view"] == "1d_comparison":
            self.window._render_1d_comparison_plot(render_context, spec)
        else:
            self.window._render_1d_plot(render_context, spec)
        screen = self.window.ax_2d

        snapshot = capture_snapshot(self.window)
        style = resolve_style("1d", None)
        options = OutputOptions(dpi=110)
        figure = render_snapshot(
            snapshot, style, {}, options, dpi=110, presentation=presentation
        )
        self.assertEqual(len(figure.axes), 1)
        return context, snapshot, screen, figure.axes[0]

    def _export(self, spec, suffix):
        self._activate(spec.page_id)
        path = self.root / f"{spec.page_id}.{suffix}"
        self.window._choose_export_path = lambda _title, _name, path=path: str(path)
        self.messages.reset_mock()
        self.window.export_current_result()
        self.app.processEvents()
        if self.messages.called:
            self.fail(f"{suffix} 导出弹出消息：{self.messages.call_args[0]}")
        self.assertTrue(path.exists(), f"导出文件不存在：{path}")
        return path, read_export(path), self.window.__dict__.get("_export_primary_x_key")

    # ---------------------------------------------------------------- 通用断言
    def _assert_screen_matches(self, context, screen):
        expected = display_context_curves(context)
        actual = axes_curves(screen)
        self.assertEqual(len(actual), len(expected))
        for index, ((x, y), (ax_x, ax_y)) in enumerate(zip(expected, actual)):
            self.assertEqual(ax_x.size, x.size, f"曲线 {index} 点数")
            np.testing.assert_array_equal(
                np.isnan(ax_y), np.isnan(y), err_msg=f"曲线 {index} NaN 位置"
            )
            np.testing.assert_array_equal(ax_x, x, err_msg=f"曲线 {index} x")
            np.testing.assert_array_equal(ax_y, y, err_msg=f"曲线 {index} y")

    def _assert_publication_matches(self, context, screen, published):
        expected = display_context_curves(context)
        actual = axes_curves(published)
        self.assertEqual(len(actual), len(expected))
        for index, ((x, y), (ax_x, ax_y)) in enumerate(zip(expected, actual)):
            self.assertEqual(ax_x.size, x.size, f"出版曲线 {index} 点数")
            np.testing.assert_array_equal(
                np.isnan(ax_y), np.isnan(y), err_msg=f"出版曲线 {index} NaN 位置"
            )
            np.testing.assert_array_equal(ax_x, x, err_msg=f"出版曲线 {index} x")
            np.testing.assert_array_equal(ax_y, y, err_msg=f"出版曲线 {index} y")

        self.assertEqual(published.get_xlabel(), screen.get_xlabel())
        self.assertEqual(published.get_ylabel(), screen.get_ylabel())
        self.assertEqual(published.xaxis_inverted(), screen.xaxis_inverted(), "横轴方向")
        screen_xlim, screen_ylim = screen.get_xlim(), screen.get_ylim()
        np.testing.assert_allclose(
            sorted(published.get_xlim()), sorted(screen_xlim), rtol=0,
            atol=1e-9 * max(1.0, abs(screen_xlim[0]), abs(screen_xlim[1])),
            err_msg="横轴范围",
        )
        np.testing.assert_allclose(
            sorted(published.get_ylim()), sorted(screen_ylim), rtol=0,
            atol=1e-9 * max(1.0, abs(screen_ylim[0]), abs(screen_ylim[1])),
            err_msg="纵轴范围",
        )

    def _crop_page(self, base, regions, title, *, page_kind=None):
        """在结果页参数上叠加 crop_regions；其余冻结参数原样保留。"""
        params = copy.deepcopy(base.params)
        params["crop_regions"] = [copy.deepcopy(region) for region in regions]
        spec = AnalysisPageSpec(
            page_id=self.window._make_page_id(),
            title=title,
            page_kind=page_kind or base.page_kind,
            source_module="data_process",
            source_page_id=base.page_id,
            data_scope_id=base.data_scope_id,
            params=params,
        )
        self.window.left_workspace.add_page(spec)
        self.app.processEvents()
        return spec

    def _assert_empty_crop_consistency(self, spec):
        """裁空页：画面显示空态，出版图与数据文件一致拒绝，不伪造数据。"""
        self.window.left_workspace.activate_page(spec.page_id)
        self.app.processEvents()
        self.assertEqual(self.window.left_workspace.current_page_id, spec.page_id)
        # 走宿主真实的空态渲染分支（_render_active_page -> _render_empty_crop）。
        self.window._render_active_page()
        self.app.processEvents()
        context = self.window.current_render_context
        self.assertTrue(context.get("crop_empty"), "裁空页应标记 crop_empty")
        self.assertEqual(len(self.window.ax_2d.lines), 0, "裁空页不应再画曲线")
        texts = [text.get_text() for text in self.window.ax_2d.texts]
        self.assertIn("当前结果没有有效数据", texts)

        with self.assertRaises(ExportError) as raised:
            capture_snapshot(self.window)
        self.assertIn("没有有效数据", str(raised.exception))

        path = self.root / f"{spec.page_id}.npz"
        self.window._choose_export_path = lambda _title, _name, path=path: str(path)
        self.messages.reset_mock()
        self.window.export_current_result()
        self.app.processEvents()
        self.assertFalse(path.exists(), "裁空页不应写出数据文件")
        self.assertTrue(self.messages.called, "裁空导出必须给出明确提示")
        self.assertEqual(self.messages.call_args[0][0], "无法导出")
        self.assertIn("没有有效数据", self.messages.call_args[0][1])

    def _assert_export_scope(self, data, descriptor):
        self.assertEqual(text_value(data, "data_scope_id"), descriptor.scope_id)
        self.assertEqual(text_value(data, "data_scope_label"), descriptor.label)
        coords = self.window.core.coords
        np.testing.assert_array_equal(
            np.asarray(data["roi_index_bounds"]).reshape(-1),
            np.asarray(descriptor.spatial_bounds, dtype=np.int64),
        )
        np.testing.assert_allclose(
            np.asarray(data["roi_physical_bounds"]).reshape(-1),
            descriptor.physical_bounds(coords),
            rtol=1e-6,
        )

    def _assert_export_matches(self, context, data, primary_key, *, tabular=False):
        raw = raw_context_curves(context)
        compare = _assert_allclose if tabular else _assert_array_equal
        if tabular:
            key = self._expected_primary_key(context)
            self.assertEqual(data["header"], [key, "intensity"])
            self.assertEqual(primary_key, key)
            compare(column(data, key), raw[0][0], "导出主坐标")
            np.testing.assert_array_equal(
                np.isnan(column(data, "intensity")), np.isnan(raw[0][1])
            )
            compare(column(data, "intensity"), raw[0][1], "导出强度")
            return
        if "intensity" in data:
            key = self._expected_primary_key(context)
            self.assertEqual(primary_key, key)
            compare(column(data, key), raw[0][0], "导出主坐标")
            np.testing.assert_array_equal(
                np.isnan(column(data, "intensity")), np.isnan(raw[0][1])
            )
            compare(column(data, "intensity"), raw[0][1], "导出强度")
            return
        self.assertIsNone(primary_key, "索引布局不应声明单一主坐标键")
        key = self._expected_primary_key(context)
        for index, (x, y) in enumerate(raw, 1):
            compare(column(data, f"{key}_{index}"), x, f"导出曲线 {index} 主坐标")
            np.testing.assert_array_equal(
                np.isnan(column(data, f"intensity_{index}")), np.isnan(y)
            )
            compare(column(data, f"intensity_{index}"), y, f"导出曲线 {index} 强度")

    def _expected_primary_key(self, context):
        key = context.get("x_axis_key")
        if key == "delay":
            assignment = getattr(self.window.core, "axis_assignment", None)
            if (
                assignment is not None
                and assignment.has_scan
                and not assignment.is_time
            ):
                return "scan_coordinates"
            return "time"
        return {"E": "E", "X": "kx", "Y": "ky"}.get(key, "x")


def _assert_array_equal(actual, expected, label):
    np.testing.assert_array_equal(actual, expected, err_msg=label)


def _assert_allclose(actual, expected, label):
    np.testing.assert_allclose(
        actual, expected, rtol=1e-6, atol=0.0, equal_nan=True, err_msg=label
    )


# ---------------------------------------------------------------------------
# EDC 页
# ---------------------------------------------------------------------------


class EdcPageExitTests(_ThreeExitFixture):
    def test_single_selection_edc_three_exits_keep_raw_order_and_frozen_metadata(self):
        spec, _result = self._selection_edc([SINGLE_BOX])
        self.assertEqual(spec.page_kind, "edc_curve")
        metadata = spec.params["curve_metadata"][0]

        context, snapshot, screen, published = self._screen_and_publication(spec)
        self._assert_screen_matches(context, screen)
        self._assert_publication_matches(context, screen, published)

        raw_x, raw_y = raw_context_curves(context)[0]
        self.assertTrue(raw_x[0] > raw_x[-1], "源能量轴必须是降序排列")
        self.assertTrue(axes_curves(screen)[0][0][0] < axes_curves(screen)[0][0][-1])
        self.assertTrue(np.any(np.isnan(raw_y)), "合成数据应在该能量通道留下 NaN")
        self.assertFalse(published.xaxis_inverted())
        self.assertEqual(snapshot.payload["flip_axis"], None)
        self.assertEqual(screen.get_xlabel(), "E (eV)")
        self.assertEqual(screen.get_ylabel(), "Intensity (a.u.)")

        for suffix in ("mat", "npz", "csv", "txt"):
            with self.subTest(export=suffix):
                _path, data, primary = self._export(spec, suffix)
                tabular = suffix in ("csv", "txt")
                self._assert_export_matches(context, data, primary, tabular=tabular)
                self.assertEqual(column(data, "E").size, raw_x.size)
                if tabular:
                    self.assertEqual(data["header"][0], "E")
                    self.assertEqual(data["header"][1], "intensity")
                    continue
                np.testing.assert_array_equal(
                    np.asarray(data["index_bounds"], dtype=np.int64).reshape(-1),
                    np.asarray(metadata["index_bounds"], dtype=np.int64),
                )
                np.testing.assert_allclose(
                    np.asarray(data["kx_range"]).reshape(-1), metadata["kx_range"]
                )
                np.testing.assert_allclose(
                    np.asarray(data["ky_range"]).reshape(-1), metadata["ky_range"]
                )
                np.testing.assert_allclose(
                    np.asarray(data["energy_range"]).reshape(-1), metadata["energy_range"]
                )
                np.testing.assert_allclose(
                    np.asarray(data["source_rotation_angle"]).reshape(-1),
                    [float(spec.params["source_rotation_angle"])],
                )
                self.assertEqual(
                    text_value(data, "data_scope_id"),
                    text_value(spec.params["source_scope_metadata"], "data_scope_id"),
                )
                self.assertEqual(
                    text_value(data, "data_scope_label"),
                    text_value(spec.params["source_scope_metadata"], "data_scope_label"),
                )

    def test_multi_selection_edc_comparison_three_exits(self):
        spec, _result = self._selection_edc([SINGLE_BOX, SECOND_BOX])
        self.assertEqual(spec.page_kind, "curve_comparison_1d")
        self.assertEqual(len(spec.params["curve_metadata"]), 2)

        context, _snapshot, screen, published = self._screen_and_publication(spec)
        self.assertEqual(context["view"], "1d_comparison")
        self._assert_screen_matches(context, screen)
        self._assert_publication_matches(context, screen, published)
        curves = raw_context_curves(context)
        self.assertEqual(len(curves), 2)
        self.assertTrue(np.any(np.isnan(curves[0][1])))
        self.assertFalse(np.any(np.isnan(curves[1][1])))
        self.assertEqual(
            [metadata["selection_index"] for metadata in spec.params["curve_metadata"]],
            [1, 2],
        )
        self.assertTrue(curves[0][0][0] > curves[0][0][-1], "源能量轴必须是降序排列")
        self.assertEqual(screen.get_xlabel(), "E (eV)")
        self.assertEqual(screen.get_ylabel(), "Intensity (a.u.)")

        # 多曲线 presentation 路径与默认 render_1d 同源同值。
        presentation_context, _snapshot, presentation_screen, presentation_published = (
            self._screen_and_publication(
                spec, presentation=Figure1DPresentation.from_dict({})
            )
        )
        self.assertEqual(len(axes_curves(presentation_published)), 2)
        self._assert_publication_matches(
            presentation_context, presentation_screen, presentation_published
        )

        for suffix in EXPORT_SUFFIXES:
            with self.subTest(export=suffix):
                _path, data, primary = self._export(spec, suffix)
                self._assert_export_matches(context, data, primary)
                for index, (metadata, curve) in enumerate(
                    zip(spec.params["curve_metadata"], curves), 1
                ):
                    np.testing.assert_array_equal(
                        np.asarray(data[f"index_bounds_{index}"], dtype=np.int64).reshape(-1),
                        np.asarray(metadata["index_bounds"], dtype=np.int64),
                    )
                    np.testing.assert_allclose(
                        np.asarray(data[f"kx_range_{index}"]).reshape(-1),
                        metadata["kx_range"],
                    )
                    np.testing.assert_allclose(
                        np.asarray(data[f"ky_range_{index}"]).reshape(-1),
                        metadata["ky_range"],
                    )
                    np.testing.assert_allclose(
                        np.asarray(data[f"energy_range_{index}"]).reshape(-1),
                        metadata["energy_range"],
                    )
                    self.assertEqual(np.asarray(data[f"E_{index}"]).size, curve[0].size)
                np.testing.assert_allclose(
                    np.asarray(data["source_rotation_angle"]).reshape(-1),
                    [float(spec.params["source_rotation_angle"])],
                )
                self.assertEqual(
                    text_value(data, "data_scope_id"),
                    text_value(spec.params["source_scope_metadata"], "data_scope_id"),
                )
                self.assertEqual(
                    text_value(data, "data_scope_label"),
                    text_value(spec.params["source_scope_metadata"], "data_scope_label"),
                )

    def test_edc_publication_flip_and_presentation_reverse_combine_once(self):
        spec, _result = self._selection_edc([SINGLE_BOX])
        context, snapshot, screen, published = self._screen_and_publication(
            spec, flip=True
        )
        self.assertEqual(context.get("x_axis_key"), "E")
        self.assertEqual(snapshot.payload["flip_axis"], "x")
        self._assert_screen_matches(context, screen)
        self.assertTrue(screen.xaxis_inverted(), "E 翻转必须镜像屏幕横轴")
        self.assertTrue(published.xaxis_inverted())
        self._assert_publication_matches(context, screen, published)

        # NaN 端点不参与 matplotlib 的数据范围：只用有限样本核对范围包含关系。
        raw_x, raw_y = raw_context_curves(context)[0]
        finite_x = raw_x[np.isfinite(raw_y)]
        self.assertLessEqual(min(published.get_xlim()), float(np.min(finite_x)))
        self.assertGreaterEqual(max(published.get_xlim()), float(np.max(finite_x)))

        presentation = Figure1DPresentation.from_dict({"figure": {"x_reverse": True}})
        reversed_context, _snapshot, _screen, reversed_published = (
            self._screen_and_publication(spec, flip=True, presentation=presentation)
        )
        self.assertFalse(
            reversed_published.xaxis_inverted(),
            "x_reverse 与 E 翻转必须合成一次方向，而不是双重反转",
        )
        np.testing.assert_allclose(
            sorted(reversed_published.get_xlim()),
            sorted(screen.get_xlim()),
            rtol=0,
            atol=1e-9,
        )
        for index, ((x, y), (ax_x, ax_y)) in enumerate(
            zip(display_context_curves(reversed_context), axes_curves(reversed_published))
        ):
            np.testing.assert_array_equal(ax_x, x, err_msg=f"presentation 曲线 {index} x")
            np.testing.assert_array_equal(ax_y, y, err_msg=f"presentation 曲线 {index} y")

    def test_roi_selection_edc_keeps_compact_domain_and_roi_metadata(self):
        descriptor = self.window._register_roi_scope(list(ROI_BOUNDS))
        home = self._home()
        home.data_scope_id = descriptor.scope_id
        self.window.global_refresh()
        self.app.processEvents()

        spec, _result = self._selection_edc([SINGLE_BOX])
        self.assertEqual(spec.data_scope_id, descriptor.scope_id)
        scope = spec.params["source_scope_metadata"]
        np.testing.assert_array_equal(
            np.asarray(scope["roi_index_bounds"]).reshape(-1), list(ROI_BOUNDS)
        )

        context, _snapshot, screen, published = self._screen_and_publication(spec)
        raw_x, raw_y = raw_context_curves(context)[0]
        coords = self.window.core.coords
        expected_x = np.asarray(coords["E"], dtype=np.float64)[2:8]
        self.assertEqual(raw_x.size, expected_x.size, "ROI 下 EDC 必须是紧凑能量域")
        np.testing.assert_array_equal(raw_x, expected_x)
        self.assertTrue(np.any(np.isnan(raw_y)), "ROI 内缺失能量通道仍应为 NaN")
        self._assert_screen_matches(context, screen)
        self._assert_publication_matches(context, screen, published)

        for suffix in EXPORT_SUFFIXES:
            with self.subTest(export=suffix):
                _path, data, primary = self._export(spec, suffix)
                self._assert_export_matches(context, data, primary)
                self.assertEqual(column(data, "E").size, expected_x.size)
                np.testing.assert_array_equal(column(data, "E"), expected_x)
                self._assert_export_scope(data, descriptor)

    def test_selection_edc_preserves_nonzero_rotation_metadata(self):
        self.window.rotation_angle = 12.5
        self.window.global_refresh()
        self.app.processEvents()

        spec, _result = self._selection_edc([SINGLE_BOX])
        self.assertEqual(float(spec.params["source_rotation_angle"]), 12.5)

        context, _snapshot, screen, published = self._screen_and_publication(spec)
        self._assert_screen_matches(context, screen)
        self._assert_publication_matches(context, screen, published)

        for suffix in EXPORT_SUFFIXES:
            with self.subTest(export=suffix):
                _path, data, primary = self._export(spec, suffix)
                self._assert_export_matches(context, data, primary)
                np.testing.assert_allclose(
                    np.asarray(data["source_rotation_angle"]).reshape(-1), [12.5]
                )

    def test_edc_log_pages_export_log10_values_on_all_exits(self):
        single, _result = self._selection_edc([SINGLE_BOX])
        single_y = raw_context_curves(self.window._compute_render_context(single))[0][1]
        self.assertTrue(np.any(np.isnan(single_y)))

        log_single = self._apply_log(single)
        context, _snapshot, screen, published = self._screen_and_publication(log_single)
        self.assertEqual(context["view"], "1d")
        self.assertIn("log10", published.get_ylabel())
        self._assert_screen_matches(context, screen)
        self._assert_publication_matches(context, screen, published)
        expected_single = log10_curve(single_y)
        np.testing.assert_array_equal(
            raw_context_curves(context)[0][1], expected_single
        )
        self.assertFalse(
            np.allclose(
                raw_context_curves(context)[0][1], single_y, rtol=0, atol=0, equal_nan=True
            )
        )
        for suffix in EXPORT_SUFFIXES:
            with self.subTest(page="single-log", export=suffix):
                _path, data, primary = self._export(log_single, suffix)
                self._assert_export_matches(context, data, primary)
                np.testing.assert_array_equal(
                    column(data, "intensity_1"), expected_single
                )
                np.testing.assert_array_equal(
                    np.asarray(data["index_bounds_1"], dtype=np.int64).reshape(-1),
                    np.asarray(single.params["curve_metadata"][0]["index_bounds"]),
                )

        comparison, _result = self._selection_edc([SINGLE_BOX, SECOND_BOX])
        comparison_curves = raw_context_curves(
            self.window._compute_render_context(comparison)
        )
        log_comparison = self._apply_log(comparison)
        context, _snapshot, screen, published = self._screen_and_publication(
            log_comparison
        )
        self.assertEqual(context["view"], "1d_comparison")
        self._assert_screen_matches(context, screen)
        self._assert_publication_matches(context, screen, published)
        expected_multi = [log10_curve(y) for _x, y in comparison_curves]
        for index, expected in enumerate(expected_multi, 1):
            np.testing.assert_array_equal(
                raw_context_curves(context)[index - 1][1], expected
            )
        for suffix in EXPORT_SUFFIXES:
            with self.subTest(page="multi-log", export=suffix):
                _path, data, primary = self._export(log_comparison, suffix)
                self._assert_export_matches(context, data, primary)
                for index, expected in enumerate(expected_multi, 1):
                    np.testing.assert_array_equal(
                        column(data, f"intensity_{index}"), expected
                    )
                    np.testing.assert_array_equal(
                        column(data, f"E_{index}"),
                        np.asarray(comparison_curves[index - 1][0]),
                    )


# ---------------------------------------------------------------------------
# 索引 E 轴（文件没有能量坐标）
# ---------------------------------------------------------------------------


class IndexEnergyEdcExitTests(_ThreeExitFixture):
    dataset = staticmethod(write_index_dataset)

    def test_index_energy_axis_three_exits(self):
        spec, _result = self._selection_edc([INDEX_BOX])
        context, _snapshot, screen, published = self._screen_and_publication(spec)
        self.assertEqual(context["x_axis_key"], "E")
        raw_x, raw_y = raw_context_curves(context)[0]
        np.testing.assert_array_equal(raw_x, np.arange(8, dtype=np.float64))
        self.assertTrue(np.isnan(raw_y[0]), "索引 0 的能量通道应保留 NaN")
        self.assertEqual(screen.get_xlabel(), "E (index)")
        self.assertEqual(published.get_xlabel(), "E (index)")
        self._assert_screen_matches(context, screen)
        self._assert_publication_matches(context, screen, published)

        flip_context, _snapshot, flip_screen, flip_published = (
            self._screen_and_publication(spec, flip=True)
        )
        self.assertTrue(flip_screen.xaxis_inverted())
        self.assertTrue(flip_published.xaxis_inverted())
        self._assert_screen_matches(flip_context, flip_screen)
        self._assert_publication_matches(flip_context, flip_screen, flip_published)

        for suffix in EXPORT_SUFFIXES:
            with self.subTest(export=suffix):
                _path, data, primary = self._export(spec, suffix)
                self._assert_export_matches(context, data, primary)
                self.assertEqual(primary, "E")
                np.testing.assert_array_equal(
                    column(data, "E"), np.arange(8, dtype=np.float64)
                )
                np.testing.assert_array_equal(
                    np.isnan(column(data, "intensity")), np.isnan(raw_y)
                )


# ---------------------------------------------------------------------------
# Energy DOS 与对数页
# ---------------------------------------------------------------------------


class EnergyDosExitTests(_ThreeExitFixture):
    def _dos_page(self, scope_id, title):
        delay = self.window.core.coords["delay"]
        interval = AxisInterval.from_indices(
            delay, 0, 1, locked=False, axis_key="delay"
        )
        spec = AnalysisPageSpec(
            page_id=self.window._make_page_id(),
            title=title,
            page_kind="energy_dos",
            source_module="data_process",
            source_page_id=self._home().page_id,
            data_scope_id=scope_id,
            params={
                "source_page_kind": "home",
                "time_interval": interval.as_dict(),
            },
        )
        self._add_and_activate(spec)
        return spec

    def _expected_intensity(self, bounds):
        """独立于宿主的参考：同一时域的 X/Y 求和。"""
        raw = np.asarray(self.window.original_raw_data, dtype=np.float64)
        if bounds is None:
            selected = raw[:, :, :, 0:2]
        else:
            x0, x1, y0, y1, e0, e1 = bounds
            selected = raw[x0 : x1 + 1, y0 : y1 + 1, e0 : e1 + 1, 0:2]
        return selected.sum(axis=(0, 1, 3))

    def test_energy_dos_full_and_roi_three_exits(self):
        descriptor = self.window._register_roi_scope(list(ROI_BOUNDS))
        coords = self.window.core.coords
        roi_probe = AnalysisPageSpec(
            page_id="roi-probe",
            title="ROI probe",
            page_kind="energy_dos",
            source_module="data_process",
            data_scope_id=descriptor.scope_id,
        )
        display_data, _upload_coords = self.window._get_display_state_for_spec(roi_probe)
        self.assertIsInstance(display_data, ScopedDataVolume)
        self.assertEqual(display_data.descriptor.spatial_bounds, tuple(ROI_BOUNDS))
        cases = (
            (
                self._dos_page("full", "Energy DOS full"),
                None,
                8,
                np.asarray(coords["E"], dtype=np.float64),
            ),
            (
                self._dos_page(descriptor.scope_id, "Energy DOS ROI"),
                ROI_BOUNDS,
                6,
                np.asarray(coords["E"], dtype=np.float64)[2:8],
            ),
        )
        for spec, bounds, expected_len, expected_x in cases:
            with self.subTest(scope=spec.data_scope_id):
                context, snapshot, screen, published = self._screen_and_publication(spec)
                self.assertIsNone(snapshot.payload["flip_axis"])
                self._assert_screen_matches(context, screen)
                self._assert_publication_matches(context, screen, published)
                raw_x, raw_y = raw_context_curves(context)[0]
                self.assertEqual(raw_x.size, expected_len, "画面与导出必须同域同点数")
                np.testing.assert_array_equal(raw_x, expected_x)
                np.testing.assert_allclose(
                    raw_y,
                    self._expected_intensity(bounds),
                    rtol=1e-5,
                    atol=1e-6,
                    equal_nan=True,
                )
                for suffix in EXPORT_SUFFIXES + ("csv", "txt"):
                    with self.subTest(export=suffix):
                        _path, data, primary = self._export(spec, suffix)
                        tabular = suffix in ("csv", "txt")
                        self._assert_export_matches(
                            context, data, primary, tabular=tabular
                        )
                        if tabular:
                            self.assertEqual(data["header"], ["E", "intensity"])
                        self.assertEqual(column(data, "E").size, expected_len)
                        if tabular:
                            np.testing.assert_allclose(
                                column(data, "E"), expected_x, rtol=1e-6, atol=0
                            )
                        else:
                            np.testing.assert_array_equal(column(data, "E"), expected_x)
                        np.testing.assert_allclose(
                            column(data, "intensity"),
                            self._expected_intensity(bounds),
                            rtol=1e-5,
                            atol=1e-6,
                            equal_nan=True,
                        )
                        if tabular:
                            continue
                        if bounds is None:
                            self.assertEqual(text_value(data, "data_scope_id"), "full")
                            self.assertNotIn("roi_index_bounds", data)
                        else:
                            self._assert_export_scope(data, descriptor)

        # ROI 页的 E 翻转与 x_reverse 只合成一次方向。
        roi_spec = cases[1][0]
        roi_context, _snapshot, roi_screen, roi_published = (
            self._screen_and_publication(roi_spec, flip=True)
        )
        self.assertTrue(roi_screen.xaxis_inverted())
        self.assertTrue(roi_published.xaxis_inverted())
        self._assert_screen_matches(roi_context, roi_screen)
        self._assert_publication_matches(roi_context, roi_screen, roi_published)
        presentation = Figure1DPresentation.from_dict({"figure": {"x_reverse": True}})
        reversed_context, _snapshot, _screen, reversed_published = (
            self._screen_and_publication(
                roi_spec, flip=True, presentation=presentation
            )
        )
        self.assertFalse(
            reversed_published.xaxis_inverted(),
            "x_reverse 与 E 翻转必须合成一次方向",
        )
        for index, ((x, y), (ax_x, ax_y)) in enumerate(
            zip(display_context_curves(reversed_context), axes_curves(reversed_published))
        ):
            np.testing.assert_array_equal(ax_x, x, err_msg=f"DOS presentation {index} x")
            np.testing.assert_array_equal(ax_y, y, err_msg=f"DOS presentation {index} y")

    def test_energy_dos_log_pages_keep_domain_and_export_log_values(self):
        descriptor = self.window._register_roi_scope(list(ROI_BOUNDS))
        for scope_id, bounds, expected_len in (
            ("full", None, 8),
            (descriptor.scope_id, ROI_BOUNDS, 6),
        ):
            with self.subTest(scope=scope_id):
                dos = self._dos_page(scope_id, f"Energy DOS {scope_id}")
                dos_y = raw_context_curves(
                    self.window._compute_render_context(dos)
                )[0][1]
                log_spec = self._apply_log(dos)
                context, _snapshot, screen, published = self._screen_and_publication(
                    log_spec
                )
                self.assertIn("log10", published.get_ylabel())
                self._assert_screen_matches(context, screen)
                self._assert_publication_matches(context, screen, published)
                expected = log10_curve(dos_y)
                self.assertEqual(raw_context_curves(context)[0][0].size, expected_len)
                np.testing.assert_array_equal(
                    raw_context_curves(context)[0][1], expected
                )
                for suffix in EXPORT_SUFFIXES:
                    with self.subTest(export=suffix):
                        _path, data, primary = self._export(log_spec, suffix)
                        self._assert_export_matches(context, data, primary)
                        self.assertEqual(column(data, "E").size, expected_len)
                        np.testing.assert_array_equal(
                            column(data, "intensity"), expected
                        )
                        if bounds is None:
                            self.assertEqual(text_value(data, "data_scope_id"), "full")
                        else:
                            self._assert_export_scope(data, descriptor)


# ---------------------------------------------------------------------------
# 插件曲线（动量轴）
# ---------------------------------------------------------------------------


class PluginCurveExitTests(_ThreeExitFixture):
    def test_momentum_plugin_curve_three_exits(self):
        plugin_curve = {
            "curve_kind": "plugin_curve",
            "curve_id": "plugin-curve-1",
            "title": "插件曲线",
            "source_title": "插件来源",
            "label": "k 方向积分",
            "xlabel": "kx (Å⁻¹)",
            "x_axis_key": "X",
            "x_data": [-1.0, -0.5, 0.0, 0.5, 1.0],
            "y_data": [1.0, 2.0, np.nan, 4.0, 5.0],
            "palette_slot": 0,
            "is_base": True,
        }
        spec = AnalysisPageSpec(
            page_id=self.window._make_page_id(),
            title="插件分析结果",
            page_kind="plugin_curve",
            source_module="extensions",
            params={
                "base_curve": plugin_curve,
                "plugin_analysis": {
                    "plugin_id": "demo.plugin",
                    "plugin_version": "2.1",
                    "snapshot_id": "snapshot-7",
                },
                "source_coord_sources": {"X": "file"},
                "source_coord_units": {"X": "Å⁻¹"},
            },
        )
        self._add_and_activate(spec)
        context, snapshot, screen, published = self._screen_and_publication(
            spec, flip=True
        )
        self.assertEqual(context["x_axis_key"], "X")
        self.assertEqual(context["xlabel"], "kx (Å⁻¹)")
        self.assertIsNone(snapshot.payload["flip_axis"])
        self.assertFalse(screen.xaxis_inverted(), "非能量轴不随 E 翻转")
        self.assertFalse(published.xaxis_inverted())
        self._assert_screen_matches(context, screen)
        self._assert_publication_matches(context, screen, published)

        self.assertEqual(screen.get_xlabel(), "kx (Å⁻¹)")
        self.assertEqual(screen.get_ylabel(), "Intensity (a.u.)")
        for suffix in EXPORT_SUFFIXES + ("csv", "txt"):
            with self.subTest(export=suffix):
                _path, data, primary = self._export(spec, suffix)
                tabular = suffix in ("csv", "txt")
                self._assert_export_matches(context, data, primary, tabular=tabular)
                if tabular:
                    self.assertEqual(data["header"], ["kx", "intensity"])
                    continue
                self.assertEqual(primary, "kx")
                np.testing.assert_array_equal(
                    column(data, "kx"), np.asarray(plugin_curve["x_data"])
                )
                self.assertTrue(np.isnan(column(data, "intensity")[2]))
                self.assertEqual(text_value(data, "x_label"), "kx (Å⁻¹)")
                self.assertEqual(text_value(data, "plugin_id"), "demo.plugin")
                self.assertEqual(text_value(data, "plugin_version"), "2.1")
                self.assertEqual(text_value(data, "snapshot_id"), "snapshot-7")
                self.assertEqual(text_value(data, "source_title"), "插件来源")


# ---------------------------------------------------------------------------
# 温度扫描（恰好两个扫描点）的 slice_dos
# ---------------------------------------------------------------------------


class SliceDosTemperatureExitTests(_ThreeExitFixture):
    dataset = staticmethod(write_temperature_dataset)

    def test_two_point_temperature_scan_three_exits(self):
        self.assertEqual(self.window.core.scan_kind, "temperature")
        self.assertEqual(self.window.core.coord_units.get("delay"), "K")
        self.assertEqual(self.window.time_space.label, "温度")
        self.assertEqual(self.window.time_space.unit, "K")

        home = self._home()
        self.window.clip_ranges = [0, 3, 0, 4, 0, 2]
        home.params["clip_ranges"] = list(self.window.clip_ranges)
        self.messages.reset_mock()
        page_id = self.window._on_page_create_requested(
            home.page_id, "builtin:slice_dos"
        )
        self.assertIsNotNone(page_id)
        self.messages.assert_not_called()
        spec = self.window.left_workspace.page_by_id(page_id)
        self.assertIsNotNone(spec)
        self._activate(spec.page_id)

        delay = np.asarray(self.window.core.coords["delay"], dtype=np.float64)
        self.assertEqual(delay.size, 2, "温度扫描边界：恰好两个扫描点")
        expected_y = np.asarray(self.raw, dtype=np.float64).sum(axis=(0, 1, 2))

        context, snapshot, screen, published = self._screen_and_publication(
            spec, flip=True
        )
        self.assertEqual(context["x_axis_key"], "delay")
        self.assertEqual(context["xlabel"], "温度 (K)")
        self.assertEqual(published.get_xlabel(), "温度 (K)")
        self.assertIsNone(snapshot.payload["flip_axis"])
        self.assertFalse(screen.xaxis_inverted(), "非时间扫描轴不随 E 翻转")
        self.assertFalse(published.xaxis_inverted())
        raw_x, raw_y = raw_context_curves(context)[0]
        self.assertEqual(raw_x.size, 2)
        np.testing.assert_array_equal(raw_x, delay)
        np.testing.assert_allclose(raw_y, expected_y, rtol=1e-6, atol=1e-9)
        self._assert_screen_matches(context, screen)
        self._assert_publication_matches(context, screen, published)

        presentation = Figure1DPresentation.from_dict({"figure": {"x_reverse": True}})
        _context, _snapshot, _screen, reversed_published = (
            self._screen_and_publication(
                spec, flip=True, presentation=presentation
            )
        )
        self.assertTrue(reversed_published.xaxis_inverted(), "x_reverse 必须生效")
        np.testing.assert_allclose(
            sorted(reversed_published.get_xlim()),
            sorted(screen.get_xlim()),
            rtol=0,
            atol=1e-9,
        )

        for suffix in EXPORT_SUFFIXES + ("csv", "txt"):
            with self.subTest(export=suffix):
                _path, data, primary = self._export(spec, suffix)
                tabular = suffix in ("csv", "txt")
                self.assertEqual(primary, "scan_coordinates")
                self._assert_export_matches(context, data, primary, tabular=tabular)
                if tabular:
                    self.assertEqual(
                        data["header"], ["scan_coordinates", "intensity"]
                    )
                    continue
                np.testing.assert_array_equal(column(data, "scan_coordinates"), delay)
                np.testing.assert_allclose(
                    column(data, "intensity"), expected_y, rtol=1e-6, atol=1e-9
                )
                self.assertEqual(text_value(data, "scan_type"), "temperature")
                self.assertEqual(text_value(data, "scan_name"), "温度")
                self.assertEqual(text_value(data, "scan_unit"), "K")


# ---------------------------------------------------------------------------
# crop_regions：裁剪、擦除与裁空
# ---------------------------------------------------------------------------


class CropRegionExitTests(_ThreeExitFixture):
    CROP = {
        "view": "1d",
        "axes": ["E (eV)", "Intensity (a.u.)"],
        "bounds": (-0.5, 0.6, -1e9, 1e9),
    }
    ERASE = {
        "view": "1d",
        "axes": ["E (eV)", "Intensity (a.u.)"],
        "bounds": (-0.2, 0.3, -1e9, 1e9),
        "operation": "erase",
    }
    EMPTY = {
        "view": "1d",
        "axes": ["E (eV)", "Intensity (a.u.)"],
        "bounds": (10.0, 12.0, -1e9, 1e9),
    }

    @staticmethod
    def _x_mask(values, bounds):
        values = np.asarray(values, dtype=np.float64)
        return (values >= bounds[0]) & (values <= bounds[1])

    def _check_crop_export(self, context, spec, expected_x, expected_y):
        for suffix in EXPORT_SUFFIXES:
            with self.subTest(page=spec.title, export=suffix):
                _path, data, primary = self._export(spec, suffix)
                self._assert_export_matches(context, data, primary)
                key = self._expected_primary_key(context)
                self.assertEqual(column(data, key).size, expected_x.size)
                np.testing.assert_array_equal(column(data, key), expected_x)
                np.testing.assert_array_equal(
                    np.isnan(column(data, "intensity")), np.isnan(expected_y)
                )
                np.testing.assert_allclose(
                    column(data, "intensity"), expected_y, rtol=0, atol=0, equal_nan=True
                )
                np.testing.assert_allclose(
                    np.asarray(data["crop_range"]).reshape(-1),
                    self.CROP["bounds"],
                )
                self.assertNotIn("erase_range", data)

    def test_single_edc_crop_erase_and_empty_regions(self):
        base, _result = self._selection_edc([SINGLE_BOX])
        base_x, base_y = raw_context_curves(self.window._compute_render_context(base))[0]

        spec = self._crop_page(base, [self.CROP], "EDC crop")
        context, _snapshot, screen, published = self._screen_and_publication(spec)
        mask = self._x_mask(base_x, self.CROP["bounds"])
        expected_x, expected_y = base_x[mask], base_y[mask]
        self.assertEqual(raw_context_curves(context)[0][0].size, int(mask.sum()))
        np.testing.assert_array_equal(raw_context_curves(context)[0][0], expected_x)
        np.testing.assert_array_equal(raw_context_curves(context)[0][1], expected_y)
        self._assert_screen_matches(context, screen)
        self._assert_publication_matches(context, screen, published)
        self._check_crop_export(context, spec, expected_x, expected_y)

        spec = self._crop_page(base, [self.ERASE], "EDC erase")
        context, _snapshot, screen, published = self._screen_and_publication(spec)
        selected = self._x_mask(base_x, self.ERASE["bounds"]) & (
            base_y >= self.ERASE["bounds"][2]
        ) & (base_y <= self.ERASE["bounds"][3])
        expected_y = np.where(selected, np.nan, base_y)
        self.assertEqual(raw_context_curves(context)[0][0].size, base_x.size)
        np.testing.assert_array_equal(
            np.isnan(raw_context_curves(context)[0][1]), np.isnan(expected_y)
        )
        self._assert_screen_matches(context, screen)
        self._assert_publication_matches(context, screen, published)
        for suffix in EXPORT_SUFFIXES:
            with self.subTest(page="EDC erase", export=suffix):
                _path, data, primary = self._export(spec, suffix)
                self._assert_export_matches(context, data, primary)
                np.testing.assert_array_equal(
                    np.isnan(column(data, "intensity")), np.isnan(expected_y)
                )
                np.testing.assert_allclose(
                    column(data, "intensity"), expected_y, rtol=0, atol=0, equal_nan=True
                )
                np.testing.assert_allclose(
                    np.asarray(data["erase_range"]).reshape(-1),
                    self.ERASE["bounds"],
                )
                self.assertNotIn("crop_range", data)

        spec = self._crop_page(base, [self.EMPTY], "EDC empty")
        self._assert_empty_crop_consistency(spec)

    def test_edc_comparison_crop_and_erase_regions(self):
        base, _result = self._selection_edc([SINGLE_BOX, SECOND_BOX])
        base_curves = raw_context_curves(
            self.window._compute_render_context(base)
        )
        self.assertEqual(len(base_curves), 2)

        crop = dict(self.CROP, view="1d_comparison")
        spec = self._crop_page(base, [crop], "EDC comparison crop")
        context, _snapshot, screen, published = self._screen_and_publication(spec)
        cropped = raw_context_curves(context)
        self.assertEqual(len(cropped), 2)
        for (base_x, base_y), (x, y) in zip(base_curves, cropped):
            mask = self._x_mask(base_x, crop["bounds"])
            np.testing.assert_array_equal(x, base_x[mask])
            np.testing.assert_array_equal(np.isnan(y), np.isnan(base_y[mask]))
            np.testing.assert_array_equal(y, base_y[mask])
        self._assert_screen_matches(context, screen)
        self._assert_publication_matches(context, screen, published)
        for suffix in EXPORT_SUFFIXES:
            with self.subTest(page="comparison crop", export=suffix):
                _path, data, primary = self._export(spec, suffix)
                self._assert_export_matches(context, data, primary)
                for index, ((base_x, _y), (x, _cy)) in enumerate(
                    zip(base_curves, cropped), 1
                ):
                    mask = self._x_mask(base_x, crop["bounds"])
                    np.testing.assert_array_equal(
                        column(data, f"E_{index}"), base_x[mask]
                    )
                np.testing.assert_allclose(
                    np.asarray(data["crop_range"]).reshape(-1), crop["bounds"]
                )

        erase = dict(self.ERASE, view="1d_comparison")
        spec = self._crop_page(base, [erase], "EDC comparison erase")
        context, _snapshot, screen, published = self._screen_and_publication(spec)
        erased = raw_context_curves(context)
        for (base_x, base_y), (x, y) in zip(base_curves, erased):
            selected = self._x_mask(base_x, erase["bounds"]) & (
                base_y >= erase["bounds"][2]
            ) & (base_y <= erase["bounds"][3])
            np.testing.assert_array_equal(x, base_x)
            np.testing.assert_array_equal(np.isnan(y), np.isnan(np.where(selected, np.nan, base_y)))
        self._assert_screen_matches(context, screen)
        self._assert_publication_matches(context, screen, published)
        for suffix in EXPORT_SUFFIXES:
            with self.subTest(page="comparison erase", export=suffix):
                _path, data, primary = self._export(spec, suffix)
                self._assert_export_matches(context, data, primary)
                for index, (_x, y) in enumerate(erased, 1):
                    np.testing.assert_array_equal(
                        np.isnan(column(data, f"intensity_{index}")), np.isnan(y)
                    )
                np.testing.assert_allclose(
                    np.asarray(data["erase_range"]).reshape(-1), erase["bounds"]
                )

    def test_energy_dos_crop_erase_and_empty_regions(self):
        dos = self._dos_page_for_crop()
        base_x, base_y = raw_context_curves(
            self.window._compute_render_context(dos)
        )[0]

        spec = self._crop_page(dos, [self.CROP], "DOS crop")
        context, _snapshot, screen, published = self._screen_and_publication(spec)
        mask = self._x_mask(base_x, self.CROP["bounds"])
        self.assertEqual(raw_context_curves(context)[0][0].size, int(mask.sum()))
        np.testing.assert_array_equal(raw_context_curves(context)[0][0], base_x[mask])
        np.testing.assert_array_equal(
            np.isnan(raw_context_curves(context)[0][1]), np.isnan(base_y[mask])
        )
        self._assert_screen_matches(context, screen)
        self._assert_publication_matches(context, screen, published)
        for suffix in EXPORT_SUFFIXES:
            with self.subTest(page="DOS crop", export=suffix):
                _path, data, primary = self._export(spec, suffix)
                self._assert_export_matches(context, data, primary)
                np.testing.assert_array_equal(column(data, "E"), base_x[mask])
                np.testing.assert_allclose(
                    column(data, "intensity"),
                    base_y[mask],
                    rtol=0,
                    atol=0,
                    equal_nan=True,
                )
                np.testing.assert_allclose(
                    np.asarray(data["crop_range"]).reshape(-1), self.CROP["bounds"]
                )

        spec = self._crop_page(dos, [self.ERASE], "DOS erase")
        context, _snapshot, screen, published = self._screen_and_publication(spec)
        selected = self._x_mask(base_x, self.ERASE["bounds"]) & (
            base_y >= self.ERASE["bounds"][2]
        ) & (base_y <= self.ERASE["bounds"][3])
        expected_y = np.where(selected, np.nan, base_y)
        np.testing.assert_array_equal(
            np.isnan(raw_context_curves(context)[0][1]), np.isnan(expected_y)
        )
        self._assert_screen_matches(context, screen)
        self._assert_publication_matches(context, screen, published)
        for suffix in EXPORT_SUFFIXES:
            with self.subTest(page="DOS erase", export=suffix):
                _path, data, primary = self._export(spec, suffix)
                self._assert_export_matches(context, data, primary)
                np.testing.assert_array_equal(
                    np.isnan(column(data, "intensity")), np.isnan(expected_y)
                )
                np.testing.assert_allclose(
                    np.asarray(data["erase_range"]).reshape(-1), self.ERASE["bounds"]
                )

        spec = self._crop_page(dos, [self.EMPTY], "DOS empty")
        self._assert_empty_crop_consistency(spec)

    def _dos_page_for_crop(self):
        delay = self.window.core.coords["delay"]
        interval = AxisInterval.from_indices(
            delay, 0, 1, locked=False, axis_key="delay"
        )
        spec = AnalysisPageSpec(
            page_id=self.window._make_page_id(),
            title="DOS crop base",
            page_kind="energy_dos",
            source_module="data_process",
            source_page_id=self._home().page_id,
            params={
                "source_page_kind": "home",
                "time_interval": interval.as_dict(),
            },
        )
        self._add_and_activate(spec)
        return spec
