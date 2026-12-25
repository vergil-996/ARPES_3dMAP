# -*- coding: utf-8 -*-
"""R6B-CropSelection：裁剪/置空执行、旋转几何重放、E 翻转规范化与多次裁剪聚焦。"""
from __future__ import annotations

import os
import unittest
from dataclasses import replace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("MPLBACKEND", "Agg")

import numpy as np
from scipy.ndimage import rotate as linear_rotate

from bandscope.contracts.data import AxisSpec, DataKind, DataScope, DataSnapshot
from bandscope.core.crop_model import CropSelection
from bandscope.builtin.crop_selection.entry import COMMAND_APPLY_CROP, COMMAND_APPLY_ERASE
from bandscope.builtin.crop_selection.model import (
    CROP_TOOL_ID,
    EVENT_APPLIED,
    SELECTION_TOOL_ID,
    apply_selection,
    build_child_params,
    build_crop_context,
    capture_geometry,
    curve_crop_context,
    default_box_selection,
    default_crop_selection,
    replay_regions,
    selection_for,
    view_axes_labels,
)
from tests.builtin.test_crop_selection_support import (
    CropFixture,
    axes_for_snapshot,
    full_axis_specs,
    make_map_snapshot,
    make_volume_snapshot,
    surface_map_model,
)


# --------------------------------------------------------------------------- 旋转参考（合成数据）

def rotation_volume(shape=(13, 17, 3)):
    x = np.arange(shape[0], dtype=np.float64)[:, None]
    y = np.arange(shape[1], dtype=np.float64)[None, :]
    peak_a = 18.0 * np.exp(-((x - 10.0) ** 2 + (y - 8.0) ** 2) / (2 * 0.48 ** 2))
    peak_b = 11.0 * np.exp(-((x - 2.0) ** 2 + (y - 8.0) ** 2) / (2 * 0.52 ** 2))
    frame = (peak_a + peak_b)[:, :, None] * np.asarray([1.0, 0.5, 1.5])
    return frame.astype(np.float32)


def rotate_frame(frame, angle):
    return linear_rotate(
        np.asarray(frame, dtype=np.float32),
        float(angle),
        axes=(0, 1),
        reshape=False,
        order=1,
        mode="constant",
        cval=0.0,
        prefilter=True,
    )


def rotated_volume_snapshot(angle, *, shape=(13, 17, 3), e_flipped=False):
    base = rotation_volume(shape)
    rotated = np.stack([rotate_frame(base[..., index], angle) for index in range(shape[2])], axis=-1)
    axes = (
        AxisSpec("X", "kx", "", np.arange(shape[0], dtype=float), True, True),
        AxisSpec("Y", "ky", "", np.arange(shape[1], dtype=float), True, True),
        AxisSpec("E", "E", "eV", np.array([1.0, 0.25, -0.5][: shape[2]]), True, False),
    )
    return DataSnapshot(
        scope=DataScope.DISPLAYED_CURRENT,
        kind=DataKind.VOLUME_3D,
        source_id="synth-3d",
        array=rotated,
        axes=axes,
        data_generation=1,
        rotation_deg=float(angle),
        e_flipped=bool(e_flipped),
        metadata={"axes_roles": ["X", "Y", "E"], "source_shape": tuple(shape)},
    )


def rotated_map_snapshot(angle, *, shape=(13, 17)):
    base = rotation_volume((shape[0], shape[1], 1))[..., 0]
    rotated = rotate_frame(base, angle)
    axes = (
        AxisSpec("X", "kx", "", np.arange(shape[0], dtype=float), True, True),
        AxisSpec("Y", "ky", "", np.arange(shape[1], dtype=float), True, True),
    )
    return DataSnapshot(
        scope=DataScope.DISPLAYED_CURRENT,
        kind=DataKind.MAP_2D,
        source_id="synth-map",
        array=rotated,
        axes=axes,
        data_generation=1,
        rotation_deg=float(angle),
        metadata={
            "axes_roles": ["X", "Y"],
            "slice": {"axis": "E", "index": 0},
            "source_shape": (shape[0], shape[1], 1),
        },
    )


def reference_mask(shape, logical_bounds, relative_angle):
    bounds = tuple(logical_bounds)
    if len(bounds) == 4:
        x_low, x_up, y_low, y_up = bounds
        e_low = e_up = 0
    else:
        x_low, x_up, y_low, y_up, e_low, e_up = bounds
    x = np.arange(shape[0], dtype=np.float64)[:, None]
    y = np.arange(shape[1], dtype=np.float64)[None, :]
    center_x = (shape[0] - 1) / 2.0
    center_y = (shape[1] - 1) / 2.0
    angle = np.deg2rad(relative_angle)
    cosine, sine = np.cos(angle), np.sin(angle)
    source_x = center_x + cosine * (x - center_x) + sine * (y - center_y)
    source_y = center_y - sine * (x - center_x) + cosine * (y - center_y)
    tolerance = 1e-9
    xy_mask = (
        (source_x >= x_low - tolerance)
        & (source_x <= x_up + tolerance)
        & (source_y >= y_low - tolerance)
        & (source_y <= y_up + tolerance)
    )
    if len(shape) == 2 or shape[2] == 1:
        return xy_mask
    e_mask = np.zeros(shape[2], dtype=bool)
    e_mask[int(np.floor(e_low)): int(np.ceil(e_up)) + 1] = True
    return xy_mask[:, :, None] & e_mask[None, None, :]


def reference_result(data, regions, angle):
    source = np.asarray(data)
    rotated = rotate_frame(source, angle)
    if rotated.ndim == 3:
        full_bounds = (0, rotated.shape[0] - 1, 0, rotated.shape[1] - 1, 0, rotated.shape[2] - 1)
    else:
        full_bounds = (0, rotated.shape[0] - 1, 0, rotated.shape[1] - 1)
    valid = reference_mask(rotated.shape, full_bounds, angle)
    for region in regions:
        mask = reference_mask(
            rotated.shape,
            region["logical_bounds"],
            float(angle) - float(region["rotation_angle"]),
        )
        if region.get("operation", "crop") == "erase":
            valid &= ~mask
        else:
            valid &= mask
    return np.where(valid, rotated, np.nan)


def embed(values, bounds, shape, fill):
    values = np.asarray(values)
    if values.shape == shape:
        return values
    result = np.full(shape, fill, dtype=values.dtype)
    result[
        int(bounds[0]): int(bounds[1]) + 1,
        int(bounds[2]): int(bounds[3]) + 1,
        int(bounds[4]): int(bounds[5]) + 1,
    ] = values
    return result


def full_actual(context, shape):
    if context.get("crop_empty"):
        return np.full(shape, np.nan, dtype=np.float64)
    if len(shape) == 2 or (len(context.get("data").shape) == 2):
        bounds = None
        data = context["data"]
        # 2D 旋转裁剪使用 plot_logical_bounds 局部定位。
        rect = context.get("plot_logical_bounds") or {}
        if len(shape) == 2 and data.shape != shape:
            bounds = (
                rect.get("x_low", 0), rect.get("x_up", shape[0] - 1),
                rect.get("y_low", 0), rect.get("y_up", shape[1] - 1),
            )
            out = np.full(shape, np.nan, dtype=np.float64)
            out[bounds[0]: bounds[1] + 1, bounds[2]: bounds[3] + 1] = data
            valid = np.ones(shape, dtype=bool)
            for key in ("spatial_valid_mask", "canvas_mask"):
                if context.get(key) is not None:
                    v = np.asarray(context[key], dtype=bool)
                    if v.shape != shape:
                        mask = np.zeros(shape, dtype=bool)
                        mask[bounds[0]: bounds[1] + 1, bounds[2]: bounds[3] + 1] = v
                        v = mask
                    valid &= v
            return np.where(valid, out, np.nan)
        return np.where(np.isfinite(context.get("canvas_mask", True)), data, np.nan) \
            if context.get("canvas_mask") is not None else data
    bounds = context.get("data_bounds")
    data = embed(context["data"], bounds, shape, np.nan)
    valid = np.ones(shape, dtype=bool)
    for key in ("spatial_valid_mask", "canvas_mask"):
        if context.get(key) is not None:
            valid &= embed(context[key], bounds, shape, False)
    return np.where(valid, data, np.nan)


def selection_3d(bounds, operation="crop", e_flip=False):
    return CropSelection(
        "3d", ("X", "Y", "E"), tuple(float(v) for v in bounds),
        e_flip=bool(e_flip), operation=operation,
    )


class ContextModelTests(unittest.TestCase):
    def test_build_context_for_2d_3d_and_1d_snapshots(self):
        map_snap = make_map_snapshot(rotation_deg=12.5, e_flipped=True)
        map_ctx = build_crop_context(map_snap, full_axes=axes_for_snapshot(map_snap))
        self.assertEqual(map_ctx["view"], "2d")
        self.assertEqual(map_ctx["plot_axes"]["x_key"], "X")
        self.assertEqual(map_ctx["plot_axes"]["y_key"], "Y")
        self.assertEqual(map_ctx["plot_logical_bounds"],
                         {"x_low": 0, "x_up": 5, "y_low": 0, "y_up": 4})
        self.assertEqual(map_ctx["slice_info"], {"axis": 2, "index": 1})
        self.assertEqual(map_ctx["data_bounds"], (0, 5, 0, 4, 1, 1))
        self.assertEqual(map_ctx["full_shape"], (6, 5, 4))
        self.assertEqual(map_ctx["rotation_angle"], 12.5)
        self.assertTrue(map_ctx["e_flip"])
        self.assertFalse(map_ctx["crop_empty"])
        self.assertEqual(view_axes_labels(map_ctx), ("kx", "ky"))

        vol_snap = make_volume_snapshot()
        vol_ctx = build_crop_context(vol_snap, full_axes=axes_for_snapshot(vol_snap))
        self.assertEqual(vol_ctx["view"], "3d")
        self.assertEqual(vol_ctx["full_shape"], (5, 4, 3))
        self.assertEqual(vol_ctx["data_bounds"], (0, 4, 0, 3, 0, 2))
        self.assertEqual(view_axes_labels(vol_ctx), ("kx", "ky", "E"))
        self.assertEqual(
            selection_for(vol_ctx).bounds, (-2.0, 2.0, 0.0, 3.0, 0.0, 2.0)
        )

        line = {
            "view": "1d", "x_data": np.arange(5.0), "y_data": np.arange(5.0),
            "xlabel": "Delay (ps)",
        }
        default = selection_for(line)
        self.assertEqual(default.view, "1d")
        self.assertEqual(default.bounds, (0.0, 4.0, 0.0, 4.0))
        cropped = apply_selection(line, replace(default, bounds=(1.0, 3.0, 1.0, 3.0)))
        np.testing.assert_array_equal(cropped["x_data"], np.array([1.0, 2.0, 3.0]))
        np.testing.assert_array_equal(cropped["y_data"], np.array([1.0, 2.0, 3.0]))

    def test_sparse_curve_default_keeps_endpoints_and_detects_one_shared_x(self):
        line = {"x_data": [3, -1], "y_data": [5, 8]}
        ctx = curve_crop_context({"ok": True, "view": "1d", "curves": [line]})
        self.assertFalse(ctx["single_x"])
        self.assertEqual(default_crop_selection(ctx).bounds, (-1, 3))

        curves = [{"x_data": [x], "y_data": [y]} for x, y in [(0, 5), (0, 8)]]
        ctx = curve_crop_context({"ok": True, "view": "1d_comparison", "curves": curves})
        self.assertTrue(ctx["single_x"])
        ctx["initial_x_range"] = (-0.05, 0.05)
        np.testing.assert_allclose(default_crop_selection(ctx).bounds, (-0.04, 0.04))
        curves[1]["x_data"] = [2]
        ctx = curve_crop_context({"ok": True, "view": "1d_comparison", "curves": curves})
        self.assertFalse(ctx["single_x"])
        self.assertEqual(default_crop_selection(ctx).bounds, (0, 2))

    def test_single_pixel_and_all_nan_maps(self):
        single = make_map_snapshot(
            x_values=[0.0], y_values=[5.0], normal_axis="E",
            array=np.array([[3.0]], dtype=np.float32),
        )
        ctx = build_crop_context(single, full_axes=axes_for_snapshot(single))
        default = selection_for(ctx)
        self.assertIsNotNone(default)
        self.assertGreater(default.bounds[1], default.bounds[0])
        self.assertGreater(default.bounds[3], default.bounds[2])
        inset = default_crop_selection(ctx)
        self.assertIsNotNone(inset)
        self.assertLess(inset.bounds[0], inset.bounds[1])

        all_nan = make_map_snapshot(array=np.full((6, 5), np.nan, dtype=np.float32))
        ctx_nan = build_crop_context(all_nan, full_axes=axes_for_snapshot(all_nan))
        self.assertTrue(ctx_nan["crop_empty"])
        self.assertIsNone(selection_for(ctx_nan))

        masked = make_map_snapshot()
        masked = replace(masked, mask=np.zeros((6, 5), dtype=bool))
        ctx_mask = build_crop_context(masked, full_axes=axes_for_snapshot(masked))
        self.assertTrue(ctx_mask["crop_empty"])

        # 从快照上下文里选择只剩一部分数据：裁剪仅保留该范围并更新物理坐标。
        snap = make_map_snapshot()
        ctx = build_crop_context(snap, full_axes=axes_for_snapshot(snap))
        selection = CropSelection("2d", ("X", "Y"), (1.0, 3.0, 20.0, 40.0))
        result = apply_selection(ctx, selection, rotation_angle=0.0)
        self.assertFalse(result["crop_empty"])
        np.testing.assert_array_equal(result["data"], np.asarray(snap.array)[1:4, 1:4])
        self.assertEqual(result["plot_logical_bounds"],
                         {"x_low": 1, "x_up": 3, "y_low": 1, "y_up": 3})

    def test_default_box_selection_inset_staircase(self):
        snap = make_map_snapshot()
        ctx = build_crop_context(snap, full_axes=axes_for_snapshot(snap))
        base = selection_for(ctx)
        spans = (base.bounds[1] - base.bounds[0], base.bounds[3] - base.bounds[2])
        expected_fractions = [0.1, 0.2, 0.3, 0.35]
        for index, fraction in enumerate(expected_fractions):
            box = default_box_selection(ctx, existing_count=index)
            x_span = box.bounds[1] - box.bounds[0]
            y_span = box.bounds[3] - box.bounds[2]
            self.assertAlmostEqual(x_span / spans[0], 1.0 - 2 * fraction, places=9)
            self.assertAlmostEqual(y_span / spans[1], 1.0 - 2 * fraction, places=9)

    def test_canonical_e_flip_region_matches_original_voxels(self):
        snap = make_volume_snapshot(e_flipped=True)
        ctx = build_crop_context(snap, full_axes=axes_for_snapshot(snap))
        selection = selection_3d((-1.0, 1.0, 1.0, 2.0, 0.0, 1.0), e_flip=True)
        captured = capture_geometry(ctx, selection, rotation_angle=0.0)
        self.assertEqual(captured.logical_bounds, (1, 3, 1, 2, 0, 1))
        from bandscope.builtin.crop_selection.model import canonical_region_selection

        canonical = canonical_region_selection(ctx, captured)
        self.assertFalse(canonical.e_flip)
        self.assertEqual(canonical.bounds, (-1.0, 1.0, 1.0, 2.0, 0.0, 1.0))
        # 同一体素集合：E 翻转只是显示镜像。
        original = apply_selection(ctx, replace(captured, e_flip=True), rotation_angle=0.0)
        replayed = apply_selection(ctx, canonical, rotation_angle=0.0)
        np.testing.assert_allclose(original["data"], replayed["data"], equal_nan=True)
        np.testing.assert_array_equal(original["data_bounds"], replayed["data_bounds"])
        self.assertEqual(original["data_bounds"], (1, 3, 1, 2, 0, 1))

    def test_build_child_params_appends_without_mutating_source(self):
        source_params = {"crop_regions": [{"legacy": True}], "inherit_camera_from": {"x": 1}, "other": 3}
        region = selection_3d((-1.0, 1.0, 1.0, 2.0, 0.0, 1.0))
        params = build_child_params(source_params, region)
        self.assertEqual(len(source_params["crop_regions"]), 1)
        self.assertIn("inherit_camera_from", source_params)
        self.assertEqual(len(params["crop_regions"]), 2)
        self.assertEqual(params["crop_regions"][0], {"legacy": True})
        self.assertEqual(params["crop_regions"][1], region.to_dict())
        self.assertNotIn("inherit_camera_from", params)
        self.assertEqual(params["other"], 3)
        self.assertIsNot(source_params["crop_regions"], params["crop_regions"])


class CropActionTests(unittest.TestCase):
    def setUp(self):
        self.fx = CropFixture(with_shell=True)
        self.addCleanup(self.fx.close)

    def test_2d_crop_creates_focused_child_with_region_and_exits_tool(self):
        page = self.fx.add_map_view("v1", "p1", params={"source_marker": 7})
        self.fx.activate_tool("v1", CROP_TOOL_ID)
        controller = self.fx.manager.crop_controller
        controller.set_selection(
            replace(controller.selection, bounds=(1.0, 3.0, 20.0, 40.0)), notify=False
        )
        result = self.fx.manager.execute_crop("v1", "crop")
        self.assertTrue(result.ok, result.message)
        self.assertEqual(result.operation, "crop")
        self.assertEqual(result.source_page_id, "p1")
        self.assertEqual(result.rotation_angle, 0.0)
        self.assertTrue(result.focused)
        calls = self.fx.workspace.create_calls
        self.assertEqual(len(calls), 1)
        call = calls[0]
        self.assertEqual(call["page_kind"], "probe:map2d")
        self.assertEqual(call["source_id"], "synth-source")
        self.assertEqual(call["parent_page_id"], "p1")
        self.assertTrue(call["open_view"] and call["activate"])
        self.assertEqual(call["title"], "裁剪 - 源页")
        params = call["params"]
        self.assertEqual(params["source_marker"], 7)
        self.assertEqual(len(params["crop_regions"]), 1)
        region = params["crop_regions"][0]
        self.assertEqual(region["view"], "2d")
        self.assertEqual(region["axes"], ("X", "Y"))
        self.assertEqual(region["operation"], "crop")
        self.assertEqual(region["rotation_angle"], 0.0)
        self.assertEqual(region["logical_bounds"], (1, 3, 1, 3))
        self.assertEqual(region["bounds"], (1.0, 3.0, 20.0, 40.0))
        # 来源页参数不被就地改写。
        self.assertEqual(self.fx.workspace.get_page("p1").provenance["params"], {"source_marker": 7})
        # 数值：只保留所选 3×3 样本。
        self.assertEqual(tuple(result.cropped["data"].shape), (3, 3))
        snap = make_map_snapshot()
        self.assertTrue(np.allclose(result.cropped["data"], np.asarray(snap.array)[1:4, 1:4]))
        # 新子页继承来源页唯一页型与父页链；活动视图聚焦到新页。
        self.assertEqual(self.fx.workspace.active_view_id, result.view_id)
        child = self.fx.workspace.get_page(result.page_id)
        self.assertEqual(child.parent_page_id, "p1")
        self.assertEqual(child.page_kind, "probe:map2d")
        self.assertEqual(len(child.provenance["params"]["crop_regions"]), 1)
        # 成功执行后自动退出源视图工具、收起浮窗；新页不分配旧草稿。
        self.assertIsNone(self.fx.active_tool("v1"))
        self.assertFalse(controller.enabled)
        self.assertFalse(controller.popup.isVisible())
        self.assertIsNotNone(controller.selection_for_page("p1"))
        self.assertIsNone(controller.selection_for_page(result.page_id))
        applied = self.fx.kernel.events(EVENT_APPLIED)
        self.assertTrue(applied)
        self.assertEqual(applied[-1][1]["page_id"], result.page_id)
        self.assertEqual(applied[-1][1]["operation"], "crop")
        self.assertTrue(applied[-1][1]["focused"])

    def test_2d_erase_keeps_outside_samples_and_empty_crop_is_rejected(self):
        page = self.fx.add_map_view("v1", "p1")
        self.fx.activate_tool("v1", CROP_TOOL_ID)
        controller = self.fx.manager.crop_controller
        controller.set_selection(
            replace(controller.selection, bounds=(2.0, 4.0, 20.0, 30.0)), notify=False
        )
        result = self.fx.manager.execute_crop("v1", "erase")
        self.assertTrue(result.ok, result.message)
        self.assertEqual(result.operation, "erase")
        data = np.asarray(result.cropped["data"])
        self.assertEqual(data.shape, (6, 5))
        self.assertTrue(np.isnan(data[2:5, 1:3]).all())
        self.assertTrue(np.isfinite(data[0]).all())
        self.assertTrue(np.isfinite(data[:, 3]).all())
        params = self.fx.workspace.create_calls[-1]["params"]
        self.assertEqual(params["crop_regions"][0]["operation"], "erase")

        # 空裁剪报错且不建页、不退出当前工具。
        self.fx.add_map_view("v2", "p2")
        self.fx.activate_tool("v2", CROP_TOOL_ID)
        controller = self.fx.manager.crop_controller
        controller.set_selection(
            replace(controller.selection, bounds=(10.0, 12.0, 20.0, 40.0)), notify=False
        )
        before = len(self.fx.workspace.create_calls)
        result = self.fx.manager.execute_crop("v2", "crop")
        self.assertFalse(result.ok)
        self.assertIn("没有有效数据", result.message)
        self.assertEqual(len(self.fx.workspace.create_calls), before)
        self.assertIn("没有有效数据", controller.popup.error_label.text())
        self.assertIsNotNone(self.fx.active_tool("v2"))

        # 全在域外的置空仍合法：数据原样保留。
        result = self.fx.manager.execute_crop("v2", "erase")
        self.assertTrue(result.ok, result.message)
        self.assertTrue(np.array_equal(
            np.nan_to_num(result.cropped["data"], nan=-1.0),
            np.nan_to_num(np.asarray(make_map_snapshot().array), nan=-1.0),
        ))

    def test_view_mismatch_and_no_page_errors(self):
        empty = self.fx.manager.execute_crop(None, "crop")
        self.assertFalse(empty.ok)
        self.assertEqual(empty.code, "no_source_page")
        self.fx.add_map_view("v1", "p1")
        wrong = selection_3d((-1.0, 1.0, 1.0, 2.0, 0.0, 1.0))
        result = self.fx.manager.execute_crop("v1", "crop", selection=wrong)
        self.assertFalse(result.ok)
        self.assertIn("不匹配", result.message)
        self.assertEqual(self.fx.workspace.create_calls, [])

    def test_workspace_view_limit_failure_is_reported(self):
        self.fx.add_map_view("v1", "p1")
        self.fx.activate_tool("v1", CROP_TOOL_ID)
        original = self.fx.workspace.create_page

        def fail(*args, **kwargs):
            return type(original(*args, **kwargs))(
                False, "view_limit", "当前已有 6 个视图", page_registered=True
            )

        self.fx.workspace.create_page = fail
        result = self.fx.manager.execute_crop("v1", "crop")
        self.assertFalse(result.ok)
        self.assertEqual(result.code, "view_limit")
        self.assertTrue(any("6 个视图" in message for _level, message in self.fx.shell.toasts))

    def test_explicit_bounds_do_not_require_an_open_popup(self):
        self.fx.add_map_view("v1", "p1")
        receipt = self.fx.shell.execute_command(COMMAND_APPLY_CROP, bounds=[1, 3, 20, 40])
        self.assertTrue(receipt.ok, receipt.message)
        self.assertTrue(receipt.result["ok"], receipt.result)
        child = self.fx.workspace.get_page(receipt.result["page_id"])
        self.assertEqual(tuple(child.provenance["params"]["crop_regions"][0]["bounds"]), (1, 3, 20, 40))

    def test_commands_apply_crop_on_active_page_and_focus_new_child(self):
        page = self.fx.add_map_view("v1", "p1")
        receipt = self.fx.shell.execute_command(COMMAND_APPLY_CROP)
        self.assertTrue(receipt.ok, receipt.message)
        self.assertTrue(receipt.result["ok"], receipt.result)
        self.assertEqual(receipt.result["operation"], "crop")
        child = self.fx.workspace.get_page(receipt.result["page_id"])
        self.assertEqual(child.parent_page_id, "p1")
        self.assertEqual(self.fx.workspace.active_view_id, receipt.result["view_id"])
        # 子页注册快照后可继续通过命令多次裁剪/置空，每次都聚焦最新页。
        snap = make_map_snapshot()
        self.fx.data.set_snapshot(child.page_id, snap)
        self.fx.shell.execute_command(COMMAND_APPLY_ERASE)
        second = self.fx.workspace.active_page()
        self.fx.data.set_snapshot(second.page_id, snap)
        self.fx.shell.execute_command(COMMAND_APPLY_CROP)
        third = self.fx.workspace.active_page()
        self.fx.data.set_snapshot(third.page_id, snap)
        self.fx.shell.execute_command(COMMAND_APPLY_ERASE)
        calls = self.fx.workspace.create_calls
        self.assertEqual(len(calls), 4)
        operations = [call["params"]["crop_regions"][-1]["operation"] for call in calls]
        self.assertEqual(operations, ["crop", "erase", "crop", "erase"])
        self.assertEqual(
            [len(call["params"]["crop_regions"]) for call in calls], [1, 2, 3, 4]
        )
        self.assertTrue(all(call["open_view"] and call["activate"] for call in calls))
        latest = self.fx.workspace.active_page()
        self.assertIsNotNone(latest)
        self.assertEqual(latest.page_id, self.fx.workspace.active_view().page_id)
        self.assertTrue(self.fx.workspace.active_view().is_focused)

    def test_2d_e_flip_crop_keeps_same_voxels_and_records_display_flag(self):
        snapshot = make_map_snapshot(e_flipped=True)
        self.fx.add_map_view(
            "vflip2d", "pflip2d", snapshot=snapshot,
            surface_model=surface_map_model("pflip2d", snapshot),
        )
        self.fx.activate_tool("vflip2d", CROP_TOOL_ID)
        controller = self.fx.manager.crop_controller
        self.assertTrue(controller.selection.e_flip)
        controller.set_selection(
            replace(controller.selection, bounds=(1.0, 3.0, 20.0, 40.0), e_flip=True),
            notify=False,
        )
        result = self.fx.manager.execute_crop("vflip2d", "crop")
        self.assertTrue(result.ok, result.message)
        region = self.fx.workspace.create_calls[-1]["params"]["crop_regions"][0]
        self.assertTrue(region["e_flip"])
        self.assertEqual(region["bounds"], (1.0, 3.0, 20.0, 40.0))
        np.testing.assert_array_equal(
            result.cropped["data"], np.asarray(snapshot.array)[1:4, 1:4]
        )
        # 同一物理选区在未翻转显示下裁出的体素完全一致。
        plain = make_map_snapshot(e_flipped=False)
        plain_ctx = build_crop_context(plain, full_axes=axes_for_snapshot(plain))
        region_plain = dict(region, e_flip=False)
        from bandscope.builtin.crop_selection.model import apply_selection as plugin_apply

        plain_result = plugin_apply(
            plain_ctx, CropSelection.from_dict(region_plain), rotation_angle=0.0
        )
        np.testing.assert_array_equal(plain_result["data"], result.cropped["data"])

    def test_3d_crop_action_region_physical_bounds_and_slice_collapse(self):
        self.fx.add_volume_view("v3d", "p3d")
        self.fx.activate_tool("v3d", CROP_TOOL_ID)
        controller = self.fx.manager.crop_controller
        controller.set_selection(
            replace(controller.selection, bounds=(-1.0, 1.0, 1.0, 2.0, 0.0, 1.0)), notify=False
        )
        result = self.fx.manager.execute_crop("v3d", "crop")
        self.assertTrue(result.ok, result.message)
        region = self.fx.workspace.create_calls[-1]["params"]["crop_regions"][0]
        self.assertEqual(region["view"], "3d")
        self.assertEqual(region["bounds"], (-1.0, 1.0, 1.0, 2.0, 0.0, 1.0))
        self.assertEqual(region["logical_bounds"], (1, 3, 1, 2, 0, 1))
        self.assertEqual(region["rotation_angle"], 0.0)
        self.assertEqual(tuple(result.cropped["data"].shape), (3, 2, 2))

        # 单层切片：3D 选区法向 E 上下界相等 -> 结果退化为 2D 切片，逻辑法向索引保留。
        self.fx.add_volume_view("v3d-2", "p3d-2")
        self.fx.activate_tool("v3d-2", CROP_TOOL_ID)
        controller = self.fx.manager.crop_controller
        controller.set_selection(
            replace(controller.selection, bounds=(-1.0, 1.0, 1.0, 2.0, 1.0, 1.0)), notify=False
        )
        result = self.fx.manager.execute_crop("v3d-2", "crop")
        self.assertTrue(result.ok, result.message)
        self.assertEqual(result.cropped["view"], "2d")
        self.assertEqual(result.cropped["slice_info"]["axis"], 2)
        self.assertEqual(result.cropped["slice_info"]["index"], 1)
        self.assertEqual(result.cropped["plot_axes"]["x_key"], "X")
        self.assertEqual(result.cropped["plot_axes"]["y_key"], "Y")

    def test_e_flip_3d_crop_stores_canonical_physical_bounds(self):
        snapshot = make_volume_snapshot(e_flipped=True)
        self.fx.add_volume_view(
            "vflip", "pflip", snapshot=snapshot, surface_model=snapshot,
        )
        self.fx.activate_tool("vflip", CROP_TOOL_ID)
        controller = self.fx.manager.crop_controller
        controller.set_selection(
            replace(controller.selection, bounds=(-1.0, 1.0, 1.0, 2.0, 0.0, 1.0), e_flip=True),
            notify=False,
        )
        result = self.fx.manager.execute_crop("vflip", "crop")
        self.assertTrue(result.ok, result.message)
        region = self.fx.workspace.create_calls[-1]["params"]["crop_regions"][0]
        self.assertFalse(region["e_flip"])
        self.assertEqual(region["bounds"], (-1.0, 1.0, 1.0, 2.0, 0.0, 1.0))
        self.assertEqual(region["logical_bounds"], (1, 3, 1, 2, 0, 1))
        np.testing.assert_array_equal(
            result.cropped["data"],
            np.asarray(snapshot.array)[1:4, 1:3, 0:2],
        )


class RotatedReplayTests(unittest.TestCase):
    def setUp(self):
        self.fx = CropFixture(with_shell=True)
        self.addCleanup(self.fx.close)

    def test_3d_rotation_geometry_replay_matches_rotated_reference(self):
        shape = (13, 17, 3)
        base = rotation_volume(shape)
        snap30 = rotated_volume_snapshot(30.0, shape=shape)
        self.fx.add_volume_view("v30", "p30", snapshot=snap30, surface_model=snap30)
        self.fx.activate_tool("v30", CROP_TOOL_ID)
        controller = self.fx.manager.crop_controller
        controller.set_selection(
            selection_3d((8.0, 11.0, 9.0, 11.0, -0.5, 1.0)), notify=False
        )
        result = self.fx.manager.execute_crop("v30", "crop")
        self.assertTrue(result.ok, result.message)
        region = self.fx.workspace.create_calls[-1]["params"]["crop_regions"][0]
        self.assertEqual(region["rotation_angle"], 30.0)
        self.assertEqual(region["logical_bounds"], (8, 11, 9, 11, 0, 2))
        self.assertFalse(region["e_flip"])

        for angle in (30.0, 0.0, 30.0):
            snapshot = rotated_volume_snapshot(angle, shape=shape)
            ctx = build_crop_context(snapshot, full_axes=axes_for_snapshot(snapshot))
            replayed = replay_regions(ctx, [region], rotation_angle=angle)
            actual = full_actual(replayed, shape)
            expected = reference_result(base, [region], angle)
            np.testing.assert_allclose(actual, expected, rtol=2e-5, atol=2e-6, equal_nan=True)

    def test_2d_rotation_geometry_replay(self):
        shape = (13, 17)
        base = rotation_volume((shape[0], shape[1], 1))[..., 0]
        snap30 = rotated_map_snapshot(30.0, shape=shape)
        self.fx.add_map_view(
            "vmap30", "pmap30", snapshot=snap30,
            surface_model=surface_map_model("pmap30", snap30),
            source_id="synth-map",
        )
        self.fx.data.set_axes(
            "synth-map",
            (
                AxisSpec("X", "kx", "", np.arange(shape[0], dtype=float), True, True),
                AxisSpec("Y", "ky", "", np.arange(shape[1], dtype=float), True, True),
                AxisSpec("E", "E", "", np.arange(1.0), True, True),
            ),
        )
        self.fx.activate_tool("vmap30", CROP_TOOL_ID)
        controller = self.fx.manager.crop_controller
        controller.set_selection(
            CropSelection("2d", ("X", "Y"), (8.0, 11.0, 9.0, 11.0)), notify=False
        )
        result = self.fx.manager.execute_crop("vmap30", "crop")
        self.assertTrue(result.ok, result.message)
        region = self.fx.workspace.create_calls[-1]["params"]["crop_regions"][0]
        self.assertEqual(region["view"], "2d")
        self.assertEqual(region["rotation_angle"], 30.0)
        self.assertEqual(region["logical_bounds"], (8, 11, 9, 11))
        for angle in (30.0, 0.0, 30.0):
            snapshot = rotated_map_snapshot(angle, shape=shape)
            ctx = build_crop_context(
                snapshot,
                full_axes=(
                    snapshot.axes[0],
                    snapshot.axes[1],
                    AxisSpec("E", "E", "", np.arange(1.0), True, True),
                ),
            )
            replayed = replay_regions(ctx, [region], rotation_angle=angle)
            actual = full_actual(replayed, shape)
            expected = reference_result(base, [region], angle)
            np.testing.assert_allclose(actual, expected, rtol=2e-5, atol=2e-6, equal_nan=True)

    def test_repeated_crop_and_erase_replay_chain_and_focus_latest_page(self):
        shape = (13, 17, 3)
        base = rotation_volume(shape)
        angles = [30.0, -20.0, 0.0, 15.0]
        operations = ["crop", "erase", "crop", "erase"]
        snap30 = rotated_volume_snapshot(angles[0], shape=shape)
        self.fx.add_volume_view("v-start", "p-start", snapshot=snap30, surface_model=snap30)
        view_id = "v-start"
        page_id = "p-start"
        for index, (angle, operation) in enumerate(zip(angles, operations)):
            snapshot = rotated_volume_snapshot(angle, shape=shape)
            if index > 0:
                view_id = f"v-step{index}"
                page = self.fx.workspace.get_page(page_id)
                self.fx.workspace.attach_existing_page(page_id, view_id)
                self.fx.models[page_id] = snapshot
                self.fx.data.set_snapshot(page_id, snapshot, view_id=view_id)
                self.fx.canvas.attach_view(view_id, page, None)
            self.fx.activate_tool(view_id, CROP_TOOL_ID)
            controller = self.fx.manager.crop_controller
            if index % 2 == 0:
                bounds = (4.0, 10.0, 5.0, 11.0, -0.5, 1.0)
            else:
                bounds = (7.0, 11.0, 7.0, 11.0, -0.5, 1.0)
            controller.set_selection(
                selection_3d(bounds, operation=operation), notify=False
            )
            result = self.fx.manager.execute_crop(view_id, operation)
            self.assertTrue(result.ok, f"{operation} @ {angle}: {result.message}")
            self.assertTrue(result.focused)
            self.assertEqual(self.fx.workspace.active_view_id, result.view_id)
            # 每次成功后工具自动退出，最新子页不继承草稿（无旧模式泄露）。
            self.assertIsNone(self.fx.active_tool(view_id))
            self.assertIsNone(controller.selection_for_page(result.page_id))
            page_id = result.page_id

        calls = self.fx.workspace.create_calls
        self.assertEqual(len(calls), 4)
        self.assertEqual(calls[0]["parent_page_id"], "p-start")
        for index in range(1, len(calls)):
            self.assertEqual(calls[index]["parent_page_id"], calls[index - 1]["page_id"])
        # 每次子页都累积完整区域链，并保留各自的创建角度与操作类型。
        for index, call in enumerate(calls):
            regions = call["params"]["crop_regions"]
            self.assertEqual(len(regions), index + 1)
            self.assertEqual(
                [region["rotation_angle"] for region in regions], angles[: index + 1]
            )
            self.assertEqual(
                [region.get("operation", "crop") for region in regions], operations[: index + 1]
            )
        final_regions = calls[-1]["params"]["crop_regions"]
        for angle in (30.0, -20.0, 0.0, 15.0):
            snapshot = rotated_volume_snapshot(angle, shape=shape)
            ctx = build_crop_context(snapshot, full_axes=axes_for_snapshot(snapshot))
            replayed = replay_regions(ctx, final_regions, rotation_angle=angle)
            actual = full_actual(replayed, shape)
            expected = reference_result(base, final_regions, angle)
            np.testing.assert_allclose(actual, expected, rtol=2e-5, atol=2e-6, equal_nan=True)


if __name__ == "__main__":
    unittest.main()
