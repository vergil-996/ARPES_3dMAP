"""统一分析入口（选区 EDC）：桌面一致性、跨页/跨源定向登记与错误路径。

用合成数据与真实主窗口构造（复用 tests/support/view_recipe.py）。桌面入口与直接程序
调用对同一来源页必须生成完全一致的 EDC；跨页、跨数据源执行时结果登记到正确的来源页，
且不打断前台视图。
"""
import copy
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
from PyQt5.QtWidgets import QApplication

from bandscope.app.analysis_operations import EdcAnalysisRequest, run_selection_edc
from bandscope.core.axis_interval import AxisInterval
from bandscope.core.crop_model import CropSelection
from tests.support.view_recipe import control_window, synthetic_npz


def _curves(spec):
    return [spec.params["base_curve"], *(spec.params.get("overlay_curves") or ())]


def _edc_source_snapshot(spec):
    """冻结来源快照；去掉来源页控件态（切页落盘会刷新它，与数据无关）。"""
    source = copy.deepcopy(spec.params["edc_source"])
    params = source.get("params")
    if isinstance(params, dict):
        params.pop("control_state", None)
    return source


def _assert_same_value(test, first, second, path="value"):
    """递归比较两个值；数组逐元素比较，其余按类型与值比较。"""
    if isinstance(first, np.ndarray) or isinstance(second, np.ndarray):
        np.testing.assert_array_equal(
            np.asarray(first), np.asarray(second), err_msg=path
        )
        return
    if isinstance(first, dict) and isinstance(second, dict):
        test.assertEqual(set(first), set(second), path)
        for key in first:
            _assert_same_value(test, first[key], second[key], f"{path}.{key}")
        return
    if isinstance(first, (list, tuple)) and isinstance(second, (list, tuple)):
        test.assertEqual(len(first), len(second), path)
        for index, (left, right) in enumerate(zip(first, second)):
            _assert_same_value(test, left, right, f"{path}[{index}]")
        return
    if (
        isinstance(first, float)
        and isinstance(second, float)
        and np.isnan(first)
        and np.isnan(second)
    ):
        return
    test.assertEqual(first, second, path)


class _EdcAnalysisFixture(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.first_path = root / "first.npz"
        self.second_path = root / "second.npz"
        self.first_data = synthetic_npz(self.first_path, seed=11)
        self.second_data = synthetic_npz(self.second_path, seed=12)
        self.window = control_window()
        # 清理顺序（LIFO）：关窗 → 等后台摘要线程读完临时文件 → 删目录。
        self.addCleanup(self.temp.cleanup)
        self.addCleanup(self._settle_background_readers)
        self.addCleanup(self.window.close)
        self.messages = Mock()
        self.window._show_message = self.messages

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
        """按当前页与当前参数重算渲染上下文（桌面入口读的就是它）。"""
        self.window.global_refresh()
        self.app.processEvents()

    def _activate(self, page_id):
        self.window.left_workspace.activate_page(page_id)
        self.app.processEvents()
        self._refresh()

    def _add_axis_page(self, source, axis_index=2):
        spec = self.window._build_canvas_axis_slice_spec(source, axis_index)
        self.assertIsNotNone(spec)
        self.window.left_workspace.add_page(spec)
        self.app.processEvents()
        self._refresh()
        return spec

    def _foreground_selections(self, selections, names=None):
        """在当前页用框选控制器准备盒框（桌面入口读的就是它）。"""
        page = self.window.left_workspace.current_spec()
        controller = self.window.selection_controller
        controller.activate(page.page_id, self.window.current_render_context)
        ids = []
        for index, selection in enumerate(selections):
            if index:
                controller.add_selection(self.window.current_render_context)
            controller.set_selection(selection, notify=False)
            ids.append(controller.active_selection_id)
        for selection_id, name in (names or {}).items():
            self.assertTrue(controller.set_name(selection_id, name))
        return ids

    def _page_selections(self, page_id, selections, names=None):
        """直接按页写入 PageSelections（控制器当前页不是目标页时用）。"""
        record = self.window.selection_controller.page_selections
        record.clear_page(page_id)
        ids = [record.add(page_id, selection) for selection in selections]
        for selection_id, name in (names or {}).items():
            self.assertTrue(record.rename(page_id, selection_id, name))
        return ids

    def _desktop_edc(self):
        page_id = self.window._create_edc_result_from_selections()
        self.assertIsNotNone(page_id)
        return self.window.left_workspace.page_by_id(page_id)

    def _direct_edc(self, **kwargs):
        self.messages.reset_mock()
        outcome = run_selection_edc(self.window, EdcAnalysisRequest(**kwargs))
        self.messages.assert_not_called()
        return outcome

    # ------------------------------------------------------------------ 断言
    def _assert_same_edc(self, desktop_spec, direct_spec, *, compare_edc_source=True):
        self.assertEqual(desktop_spec.page_kind, direct_spec.page_kind)
        self.assertEqual(desktop_spec.source_page_id, direct_spec.source_page_id)
        self.assertEqual(desktop_spec.source_title, direct_spec.source_title)
        desktop_curves, direct_curves = _curves(desktop_spec), _curves(direct_spec)
        self.assertEqual(len(desktop_curves), len(direct_curves))
        for index, (first, second) in enumerate(zip(desktop_curves, direct_curves)):
            for key in (
                "curve_kind",
                "title",
                "source_title",
                "label",
                "xlabel",
                "palette_slot",
                "is_base",
            ):
                self.assertEqual(first[key], second[key], f"curve[{index}].{key}")
            np.testing.assert_array_equal(first["x_data"], second["x_data"])
            np.testing.assert_allclose(
                first["y_data"], second["y_data"], rtol=0, atol=0, equal_nan=True
            )
        desktop_metadata = desktop_spec.params["curve_metadata"]
        direct_metadata = direct_spec.params["curve_metadata"]
        self.assertEqual(len(desktop_metadata), len(direct_metadata))
        for index, (first, second) in enumerate(zip(desktop_metadata, direct_metadata)):
            self.assertEqual(set(first), set(second))
            for key in first:
                if key == "curve_id":
                    continue
                _assert_same_value(
                    self, first[key], second[key], f"metadata[{index}].{key}"
                )
        keys = [
            "source_page_id",
            "source_page_kind",
            "source_view",
            "source_full_shape",
            "source_data_bounds",
            "source_rotation_angle",
            "source_scope_metadata",
        ]
        for key in keys:
            _assert_same_value(
                self, desktop_spec.params.get(key), direct_spec.params.get(key), key
            )
        if compare_edc_source:
            # 冻结来源快照逐项一致；只有来源页控件态随切页落盘刷新，不参与比较。
            _assert_same_value(
                self,
                _edc_source_snapshot(desktop_spec),
                _edc_source_snapshot(direct_spec),
                "edc_source",
            )


class DesktopAndDirectParityTests(_EdcAnalysisFixture):
    def test_home_page_desktop_and_direct_calls_produce_identical_edc(self):
        self._load(self.first_path)
        home = self.window.left_workspace.current_spec()
        self._set_range(home, 0, 1)
        self._foreground_selections(
            [
                CropSelection("3d", ("X", "Y", "E"), (-1.0, -0.5, -2.0, 2.0, -1.0, 1.0)),
                CropSelection("3d", ("X", "Y", "E"), (0.5, 1.0, 0.0, 2.0, -1.0, 1.0)),
            ]
        )

        desktop_spec = self._desktop_edc()
        self.assertEqual(desktop_spec.source_page_id, home.page_id)

        outcome = self._direct_edc(page_id=home.page_id, activate=False)

        self.assertTrue(outcome.ok, outcome.error_message)
        self.assertFalse(outcome.activated)
        self.assertEqual(outcome.source_page_id, home.page_id)
        self.assertIsNotNone(outcome.result_page_id)
        direct_spec = self.window.left_workspace.page_by_id(outcome.result_page_id)
        self.assertIsNotNone(direct_spec)
        # 直接调用不切当前页、不开新视图。
        self.assertEqual(self.window.left_workspace.current_page_id, desktop_spec.page_id)
        self._assert_same_edc(desktop_spec, direct_spec)

    def test_rotated_home_with_named_boxes_matches_desktop_result(self):
        self._load(self.first_path)
        home = self.window.left_workspace.current_spec()
        self._set_range(home, 0, 0)
        self.window.on_rotation_angle_changed(15.0)
        self.app.processEvents()
        ids = self._foreground_selections(
            [
                CropSelection("3d", ("X", "Y", "E"), (-1.0, -0.5, -2.0, 2.0, -1.0, 1.0)),
                CropSelection("3d", ("X", "Y", "E"), (0.5, 1.0, 0.0, 2.0, -1.0, 1.0)),
            ]
        )
        self.assertTrue(self.window.selection_controller.set_name(ids[1], "Γ点 A"))

        desktop_spec = self._desktop_edc()
        self.assertEqual(desktop_spec.params["source_rotation_angle"], 15.0)

        outcome = self._direct_edc(page_id=home.page_id, activate=False)

        self.assertTrue(outcome.ok, outcome.error_message)
        direct_spec = self.window.left_workspace.page_by_id(outcome.result_page_id)
        self.assertEqual(direct_spec.params["source_rotation_angle"], 15.0)
        self.assertEqual(
            [curve["title"] for curve in _curves(direct_spec)],
            [curve["title"] for curve in _curves(desktop_spec)],
        )
        self.assertIn("Γ点 A", [curve["title"] for curve in _curves(direct_spec)])
        # 非当前页按它自己保存的角度重建，不借用也不改写窗口的实时角度。
        self.assertEqual(self.window.rotation_angle, 15.0)
        self._assert_same_edc(desktop_spec, direct_spec)

    def test_axis_page_with_crop_and_erase_chain_matches_desktop_result(self):
        self._load(self.first_path)
        home = self.window.left_workspace.current_spec()
        self._set_range(home, 0, 0)
        axis = self._add_axis_page(home, 2)
        self._set_range(axis, 0, 1)
        axis.page_kind = "axis_integral_crop"
        axis.params["crop_base_rect"] = None
        axis.params["crop_regions"] = [
            CropSelection("2d", ("X", "Y"), (-0.5, 0.5, -1.0, 1.0)).to_dict(),
            CropSelection(
                "2d", ("X", "Y"), (0.0, 0.5, 0.0, 1.0), operation="erase"
            ).to_dict(),
        ]
        axis.params.update(crop_k_low=1, crop_k_up=4, crop_e_low=1, crop_e_up=5)
        self._refresh()
        self._foreground_selections(
            [CropSelection("2d", ("X", "Y"), (-1.0, 1.0, -2.0, 2.0))]
        )

        desktop_spec = self._desktop_edc()
        self.assertEqual(desktop_spec.params["source_view"], "2d")

        outcome = self._direct_edc(page_id=axis.page_id, activate=False)

        self.assertTrue(outcome.ok, outcome.error_message)
        direct_spec = self.window.left_workspace.page_by_id(outcome.result_page_id)
        self.assertEqual(direct_spec.params["source_view"], "2d")
        self._assert_same_edc(desktop_spec, direct_spec)


class SameSourceNonCurrentPageTests(_EdcAnalysisFixture):
    def test_direct_call_on_non_current_page_registers_under_it(self):
        self._load(self.first_path)
        home = self.window.left_workspace.current_spec()
        self._set_range(home, 0, 0)
        self.window.on_rotation_angle_changed(15.0)
        self.app.processEvents()
        ids = self._foreground_selections(
            [
                CropSelection("3d", ("X", "Y", "E"), (-1.0, -0.5, -2.0, 2.0, -1.0, 1.0)),
                CropSelection("3d", ("X", "Y", "E"), (0.5, 1.0, 0.0, 2.0, -1.0, 1.0)),
            ]
        )
        self.assertTrue(self.window.selection_controller.set_name(ids[0], "Z1"))
        self.assertTrue(self.window.selection_controller.set_name(ids[1], "Z2"))
        axis = self._add_axis_page(home, 2)
        self.window.on_rotation_angle_changed(0.0)
        self.app.processEvents()
        self._foreground_selections(
            [CropSelection("2d", ("X", "Y"), (-1.0, 1.0, -2.0, 2.0))]
        )

        # 参照：把主页切到前台做一次桌面创建。
        self._activate(home.page_id)
        self.window.on_rotation_angle_changed(15.0)
        self.app.processEvents()
        reference = self._desktop_edc()
        self.assertEqual(reference.params["source_rotation_angle"], 15.0)

        # 回到轴积分页：它是当前页，角度 0°。
        self._activate(axis.page_id)
        self.window.on_rotation_angle_changed(0.0)
        self.app.processEvents()
        front_page_id = self.window.left_workspace.current_page_id
        front_angle = float(self.window.rotation_angle)
        front_views = list(self.window.left_workspace.view_grid.view_ids())
        front_target = self.window.source_manager.active().target_page_id

        outcome = self._direct_edc(page_id=home.page_id, activate=False)

        self.assertTrue(outcome.ok, outcome.error_message)
        self.assertFalse(outcome.activated)
        self.assertEqual(outcome.source_page_id, home.page_id)
        # 前台仍停在轴积分页，活动视图与窗口角度都没变。
        self.assertEqual(self.window.left_workspace.current_page_id, front_page_id)
        self.assertEqual(float(self.window.rotation_angle), front_angle)
        self.assertEqual(list(self.window.left_workspace.view_grid.view_ids()), front_views)
        self.assertEqual(
            self.window.source_manager.active().target_page_id, front_target
        )
        # 结果挂在主页下，归属当前数据源。
        page = self.window.left_workspace.page_by_id(outcome.result_page_id)
        self.assertIsNotNone(page)
        self.assertEqual(page.source_page_id, home.page_id)
        self.assertEqual(
            self.window.source_manager.owner_of(page.page_id),
            self.window.source_manager.active_id,
        )
        self.assertEqual(
            self.window.left_workspace._parent_page_id_for_id(page.page_id),
            home.page_id,
        )
        # 曲线数值与自定义名称与主页在前台执行的结果完全一致。
        self.assertEqual(
            [curve["title"] for curve in _curves(page)], ["Z1", "Z2"]
        )
        self._assert_same_edc(reference, page, compare_edc_source=False)
        # 控件态继承自主页（角度 15°），不是当前屏幕页（角度 0°）。
        self.assertEqual(
            page.params["control_state"]["image"]["rotation_angle"], 15.0
        )

        # 激活该 EDC 页后可正常渲染；调整时间区间重算不残留修改窗口角度。
        self._activate(page.page_id)
        context = self.window._compute_render_context(page)
        self.assertIsNotNone(context)
        angle_before = float(self.window.rotation_angle)
        page.params["time_interval"] = AxisInterval.from_indices(
            self.window.core.coords["delay"], 2, 2, locked=True, axis_key="delay"
        ).as_dict()
        recomputed = self.window._recompute_edc_time_curves(page)
        self.assertIsNotNone(recomputed)
        self.assertEqual(float(self.window.rotation_angle), angle_before)
        self.assertEqual(
            recomputed["curve_metadata"][0]["source_t_indices"], (2, 2)
        )


class InactiveSourceTests(_EdcAnalysisFixture):
    def test_direct_call_on_inactive_source_registers_there(self):
        first_id = self._load(self.first_path)
        first_home = self.window.left_workspace.current_spec()
        self._set_range(first_home, 0, 0)
        self.window.on_rotation_angle_changed(12.0)
        self.app.processEvents()
        first_ids = self._foreground_selections(
            [
                CropSelection("3d", ("X", "Y", "E"), (-1.0, -0.5, -2.0, 2.0, -1.0, 1.0)),
                CropSelection("3d", ("X", "Y", "E"), (0.5, 1.0, 0.0, 2.0, -1.0, 1.0)),
            ]
        )
        self.assertTrue(self.window.selection_controller.set_name(first_ids[0], "甲一"))
        first_axis = self._add_axis_page(first_home, 2)
        self._set_range(first_axis, 0, 1)
        self._foreground_selections(
            [CropSelection("2d", ("X", "Y"), (-1.0, 1.0, -2.0, 2.0))]
        )

        # 参照：甲源前台桌面创建（主页与轴积分页各一次）。
        self._activate(first_home.page_id)
        self.window.on_rotation_angle_changed(12.0)
        self.app.processEvents()
        home_reference = self._desktop_edc()
        self._activate(first_axis.page_id)
        axis_reference = self._desktop_edc()

        # 停在甲源轴积分页时切到乙源。
        self._activate(first_axis.page_id)
        second_id = self._load(self.second_path)
        self.assertNotEqual(second_id, first_id)
        second_home = self.window.left_workspace.current_spec()
        self._set_range(second_home, 1, 1)
        self._foreground_selections(
            [CropSelection("3d", ("X", "Y", "E"), (-1.0, 1.0, -2.0, 2.0, -1.0, 1.0))]
        )
        self._desktop_edc()
        second_front = self.window.left_workspace.current_page_id
        second_angle = float(self.window.rotation_angle)
        second_views = list(self.window.left_workspace.view_grid.view_ids())
        second_titles = list(self.window.left_workspace.page_tree.entry_titles())
        second_context = self.window.current_render_context
        second_context_data = {
            key: np.array(second_context[key], copy=True)
            for key in ("data", "x_data", "y_data")
            if key in second_context
        }
        second_pages = set(self.window.left_workspace.page_specs)
        first_session = self.window.source_manager.get(first_id)
        first_target = first_session.target_page_id
        first_pages_before = {
            spec.page_id for spec in first_session.state["workspace"]["pages"]
        }

        home_outcome = self._direct_edc(
            source_id=first_id, page_id=first_home.page_id
        )
        axis_outcome = self._direct_edc(page_id=first_axis.page_id)

        for outcome in (home_outcome, axis_outcome):
            self.assertTrue(outcome.ok, outcome.error_message)
            self.assertFalse(outcome.activated)
            self.assertEqual(outcome.source_id, first_id)
        self.assertEqual(home_outcome.source_page_id, first_home.page_id)
        self.assertEqual(axis_outcome.source_page_id, first_axis.page_id)

        # 乙源仍是活动源：当前页、角度、视图、页面树与渲染上下文都没变。
        self.assertEqual(self.window.source_manager.active_id, second_id)
        self.assertEqual(self.window.left_workspace.current_page_id, second_front)
        self.assertEqual(float(self.window.rotation_angle), second_angle)
        self.assertEqual(list(self.window.left_workspace.view_grid.view_ids()), second_views)
        self.assertEqual(
            list(self.window.left_workspace.page_tree.entry_titles()), second_titles
        )
        self.assertIs(self.window.current_render_context, second_context)
        for key, values in second_context_data.items():
            np.testing.assert_array_equal(second_context[key], values)
        self.assertEqual(set(self.window.left_workspace.page_specs), second_pages)
        for outcome in (home_outcome, axis_outcome):
            self.assertNotIn(outcome.result_page_id, second_pages)

        # 新 EDC 页登记在甲源里，归属甲源，离开时的目标页没被覆盖。
        first_pages = list(first_session.state["workspace"]["pages"])
        new_ids = {home_outcome.result_page_id, axis_outcome.result_page_id}
        self.assertEqual(
            {spec.page_id for spec in first_pages} - first_pages_before, new_ids
        )
        for page_id in new_ids:
            self.assertEqual(self.window.source_manager.owner_of(page_id), first_id)
        self.assertEqual(first_session.target_page_id, first_target)
        home_page = next(
            spec for spec in first_pages if spec.page_id == home_outcome.result_page_id
        )
        axis_page = next(
            spec for spec in first_pages if spec.page_id == axis_outcome.result_page_id
        )
        self.assertEqual(home_page.source_page_id, first_home.page_id)
        self.assertEqual(axis_page.source_page_id, first_axis.page_id)

        # 切回甲源：先恢复到离开时的原活动页，页面树里能看到挂在来源页下的新 EDC 页。
        self.assertTrue(self.window.activate_source(first_id))
        self.app.processEvents()
        self.assertEqual(
            self.window.left_workspace.current_page_id, first_axis.page_id
        )
        restored_home = self.window.left_workspace.page_by_id(
            home_outcome.result_page_id
        )
        restored_axis = self.window.left_workspace.page_by_id(
            axis_outcome.result_page_id
        )
        self.assertIsNotNone(restored_home)
        self.assertIsNotNone(restored_axis)
        self.assertEqual(
            self.window.left_workspace._parent_page_id_for_id(restored_home.page_id),
            first_home.page_id,
        )
        self.assertEqual(
            self.window.left_workspace._parent_page_id_for_id(restored_axis.page_id),
            first_axis.page_id,
        )
        # 曲线数值与甲源前台桌面创建的结果逐点一致。
        self._assert_same_edc(home_reference, restored_home, compare_edc_source=False)
        self._assert_same_edc(axis_reference, restored_axis, compare_edc_source=False)

        # 激活后台生成的 EDC 页可正常渲染与时间重算。
        self._activate(restored_home.page_id)
        self.assertIsNotNone(self.window._compute_render_context(restored_home))
        angle_before = float(self.window.rotation_angle)
        restored_home.params["time_interval"] = AxisInterval.from_indices(
            self.window.core.coords["delay"], 2, 2, locked=True, axis_key="delay"
        ).as_dict()
        recomputed = self.window._recompute_edc_time_curves(restored_home)
        self.assertIsNotNone(recomputed)
        self.assertEqual(float(self.window.rotation_angle), angle_before)


    def test_inactive_source_page_with_local_crop_denoise_reads_its_own_data(self):
        from bandscope.processing.denoise_engines import DenoiseEngines

        first_id = self._load(self.first_path)
        first_home = self.window.left_workspace.current_spec()
        self._set_range(first_home, 0, 0)
        self.window.global_denoise_methods = [DenoiseEngines.SG_METHOD_NAME]
        first_home.params["local_crop_denoise"] = True
        first_home.params["crop_regions"] = [
            CropSelection(
                "3d", ("X", "Y", "E"), (-1.0, 0.5, -2.0, 2.0, -1.0, 1.0)
            ).to_dict()
        ]
        self._refresh()
        self._foreground_selections(
            [CropSelection("3d", ("X", "Y", "E"), (-1.0, -0.5, -2.0, 2.0, -1.0, 1.0))]
        )
        reference = self._desktop_edc()

        self._load(self.second_path)
        second_data = self.window.original_raw_data
        second_angle = float(self.window.rotation_angle)

        outcome = self._direct_edc(source_id=first_id, page_id=first_home.page_id)

        self.assertTrue(outcome.ok, outcome.error_message)
        # 局部裁剪去噪读的是甲源自己的数据与去噪配置；前台数据与角度原样。
        self.assertIs(self.window.original_raw_data, second_data)
        self.assertEqual(float(self.window.rotation_angle), second_angle)
        self.assertTrue(self.window.activate_source(first_id))
        self.app.processEvents()
        page = self.window.left_workspace.page_by_id(outcome.result_page_id)
        self.assertIsNotNone(page)
        self._assert_same_edc(reference, page, compare_edc_source=False)


class ExplicitSelectionTests(_EdcAnalysisFixture):
    def test_explicit_selections_without_registration_touch_nothing(self):
        self._load(self.first_path)
        home = self.window.left_workspace.current_spec()
        self._set_range(home, 0, 1)
        self._foreground_selections(
            [CropSelection("3d", ("X", "Y", "E"), (-1.0, -0.5, -2.0, 2.0, -1.0, 1.0))]
        )
        record = self.window.selection_controller.page_selections
        before_entries = record.entries_for_page(home.page_id)
        pages_before = set(self.window.left_workspace.page_specs)
        current_before = self.window.left_workspace.current_page_id
        explicit = [
            CropSelection("3d", ("X", "Y", "E"), (0.5, 1.0, 0.0, 2.0, -1.0, 1.0))
        ]

        trial = self._direct_edc(
            page_id=home.page_id, selections=explicit, register=False
        )

        self.assertTrue(trial.ok, trial.error_message)
        self.assertIsNone(trial.result_page_id)
        self.assertFalse(trial.activated)
        # 不改写 PageSelections，不向任何数据源登记页面。
        self.assertEqual(record.entries_for_page(home.page_id), before_entries)
        self.assertEqual(set(self.window.left_workspace.page_specs), pages_before)
        self.assertEqual(self.window.left_workspace.current_page_id, current_before)
        payload = trial.to_dict(include_curves=True)
        json.dumps(payload)
        self.assertEqual(len(payload["curves"]), 1)
        self.assertEqual(payload["curves"][0]["x_data"], trial.result.curves[0]["x_data"])

        registered = self._direct_edc(
            page_id=home.page_id, selections=explicit, register=True, activate=False
        )
        self.assertTrue(registered.ok, registered.error_message)
        page = self.window.left_workspace.page_by_id(registered.result_page_id)
        np.testing.assert_allclose(
            page.params["base_curve"]["y_data"],
            payload["curves"][0]["y_data"],
            rtol=0,
            atol=0,
            equal_nan=True,
        )
        # 显式选区同样不改写框选记录。
        self.assertEqual(record.entries_for_page(home.page_id), before_entries)


class ErrorPathTests(_EdcAnalysisFixture):
    def _assert_failed(self, outcome, code):
        self.assertFalse(outcome.ok)
        self.assertEqual(outcome.error_code, code)
        self.assertTrue(outcome.error_message)
        self.assertIsNone(outcome.result_page_id)
        self.messages.assert_not_called()

    def test_mismatched_owner_missing_page_and_closing_source(self):
        first_id = self._load(self.first_path)
        first_home = self.window.left_workspace.current_spec()
        second_id = self._load(self.second_path)
        second_home = self.window.left_workspace.current_spec()
        self._foreground_selections(
            [CropSelection("3d", ("X", "Y", "E"), (-1.0, 1.0, -2.0, 2.0, -1.0, 1.0))]
        )
        pages_before = set(self.window.left_workspace.page_specs)
        current_before = self.window.left_workspace.current_page_id

        self._assert_failed(
            self._direct_edc(source_id=second_id, page_id=first_home.page_id),
            "source_page_mismatch",
        )
        self._assert_failed(
            self._direct_edc(page_id="no-such-page"), "page_not_found"
        )
        self._assert_failed(
            self._direct_edc(source_id="no-such-source"), "source_not_found"
        )
        self.window.source_manager.mark_closing(first_id)
        try:
            self._assert_failed(
                self._direct_edc(source_id=first_id, page_id=first_home.page_id),
                "source_closing",
            )
        finally:
            self.window.source_manager.unmark_closing(first_id)

        # 不建半成品页，不改变当前活动源、活动页。
        self.assertEqual(set(self.window.left_workspace.page_specs), pages_before)
        self.assertEqual(self.window.left_workspace.current_page_id, current_before)
        self.assertEqual(self.window.source_manager.active_id, second_id)

    def test_slice_state_empty_selections_and_disjoint_selection(self):
        self._load(self.first_path)
        home = self.window.left_workspace.current_spec()
        self._set_range(home, 0, 0)
        axis = self._add_axis_page(home, 2)
        # 主页停在 2D 切片态时不支持选区 EDC：切片态在离开主页时落盘。
        self._activate(home.page_id)
        self.window.home_slice_info = {"axis": 2, "index": 3, "mode": "slice"}
        self._activate(axis.page_id)
        self.assertIsNotNone(home.params.get("home_slice_info"))
        pages_before = set(self.window.left_workspace.page_specs)

        self._assert_failed(
            self._direct_edc(page_id=home.page_id), "unsupported_page_kind"
        )
        # 空选区：轴积分页没有任何框选。
        self._assert_failed(
            self._direct_edc(page_id=axis.page_id), "no_selections"
        )
        # 越界选区：与坐标没有交集。
        self._assert_failed(
            self._direct_edc(
                page_id=axis.page_id,
                selections=[CropSelection("2d", ("X", "Y"), (10.0, 11.0, 0.0, 1.0))],
            ),
            "no_valid_samples",
        )
        self.assertEqual(set(self.window.left_workspace.page_specs), pages_before)
        self.assertEqual(self.window.left_workspace.current_page_id, axis.page_id)


if __name__ == "__main__":
    unittest.main()
