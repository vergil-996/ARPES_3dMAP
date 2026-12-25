# -*- coding: utf-8 -*-
"""路径切片页裁剪/框选：专用上下文、采样序号锚、越界夹持与定标参数换算（合成数据）。"""
from __future__ import annotations

import copy
import os
import unittest
from dataclasses import replace
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("MPLBACKEND", "Agg")

import numpy as np

from bandscope.contracts.canvas import EventAction, Rect2D
from bandscope.contracts.data import AxisSpec, DataKind, DataScope, DataSnapshot
from bandscope.contracts.services import EXT_PAGE_TYPES, EXT_UI_SLOTS, PageRecord
from bandscope.contracts.ui import WorkspaceContext
from bandscope.core.crop_model import CropSelection
from bandscope.core.path_slice import PathSliceModel
from bandscope.processing.path_slice import PathSliceSampler

from bandscope.builtin.crop_selection import entry as crop_entry
from bandscope.builtin.crop_selection.entry import (
    COMMAND_ADD_SELECTION,
    COMMAND_COMMIT_DRAFT_SELECTIONS,
    COMMAND_DRAFT_SELECTIONS,
    COMMAND_LIST_SELECTIONS,
    COMMAND_RESTORE_SELECTIONS,
)
from bandscope.builtin.crop_selection.model import (
    CROP_ANCHOR_ID,
    CROP_TOOL_ID,
    EVENT_DRAFT_CHANGED,
    EVENT_SELECTION_CHANGED,
    NEW_REGION_ITEM_ID,
    PATH_SLICE_PAGE_KIND,
    SELECTION_ANCHOR_ID,
    SELECTION_TOOL_ID,
    build_path_crop_context,
    capture_geometry,
)
from bandscope.builtin.data import page_geometry
from bandscope.builtin.slicing.path_pages import (
    _write_replayed_sample_intensity,
    compute_path_model,
)
from tests.builtin.test_canvas_helpers import FakePageProvider, ensure_app
from tests.builtin.test_crop_selection_support import CropFixture


# --------------------------------------------------------------------------- 合成数据与夹具

class _VolumeDataStub:
    """只实现 capture_view_data 的来源数据替身；source_raw 固定返回合成体积。"""

    def __init__(self, snapshot: DataSnapshot) -> None:
        self.snapshot = snapshot

    def capture_view_data(self, view_id=None, page_id=None, **kwargs):
        return self.snapshot


def _path_snapshot(
    *,
    k_full,
    e_full,
    data_k_e,
    k_trim=None,
    e_trim=None,
    e_flipped=False,
    page_id="p-path",
) -> DataSnapshot:
    k = np.asarray(k_full, dtype=float).reshape(-1)
    e = np.asarray(e_full, dtype=float).reshape(-1)
    data = np.asarray(data_k_e, dtype=float)
    if data.shape != (k.size, e.size):
        raise ValueError("合成路径数据形状与 k/E 网格不一致。")
    k_trim = [0, int(k.size) - 1] if k_trim is None else [int(v) for v in k_trim]
    e_trim = [0, int(e.size) - 1] if e_trim is None else [int(v) for v in e_trim]
    # 与 compute_path_model 一致：快照数组只含当前显示窗（(E, k) 方向）。
    window = data[k_trim[0]:k_trim[1] + 1, e_trim[0]:e_trim[1] + 1]
    return DataSnapshot(
        scope=DataScope.DISPLAYED_CURRENT,
        kind=DataKind.MAP_2D,
        source_id="synth-path",
        array=np.ascontiguousarray(window.T),
        axes=(
            AxisSpec("K", "k", "", k[k_trim[0]:k_trim[1] + 1], True, True),
            AxisSpec("E", "E", "", e[e_trim[0]:e_trim[1] + 1], True, True),
        ),
        data_generation=1,
        page_id=str(page_id),
        e_flipped=bool(e_flipped),
        rotation_deg=0.0,
        metadata={
            "path_k_full": [float(v) for v in k],
            "path_e_full": [float(v) for v in e],
            "path_k_trim": k_trim,
            "path_e_trim": e_trim,
            "path_segments": [],
        },
    )


def _volume_snapshot(
    *,
    x_values=None,
    y_values=None,
    e_values=None,
    array=None,
    units="",
    data_generation=1,
) -> DataSnapshot:
    x = np.asarray(
        np.arange(7, dtype=float) if x_values is None else x_values, dtype=float
    )
    y = np.asarray(
        np.arange(5, dtype=float) if y_values is None else y_values, dtype=float
    )
    e = np.asarray(
        np.arange(8, dtype=float) if e_values is None else e_values, dtype=float
    )
    if array is None:
        nx, ny, ne = x.size, y.size, e.size
        data = (
            1.0
            + np.arange(nx, dtype=float)[:, None, None] * 100.0
            + np.arange(ny, dtype=float)[None, :, None] * 10.0
            + np.arange(ne, dtype=float)[None, None, :]
        )
    else:
        data = np.asarray(array, dtype=float)
    return DataSnapshot(
        scope=DataScope.DISPLAYED_CURRENT,
        kind=DataKind.VOLUME_3D,
        source_id="synth-path",
        array=data,
        axes=(
            AxisSpec("X", "kx", units, x, True, True),
            AxisSpec("Y", "ky", units, y, True, True),
            AxisSpec("E", "E", "eV", e, True, True),
        ),
        data_generation=int(data_generation),
        metadata={"axes_roles": ["X", "Y", "E"]},
    )


def _path_params(nodes=((0.0, 0.0, "P1"), (4.0, 0.0, "P2")), **extra) -> dict:
    params = {
        "path_nodes": [
            {"x": float(x), "y": float(y), "label": str(label)}
            for x, y, label in nodes
        ]
    }
    model = PathSliceModel.from_params(params)
    model.write_params(params)
    params["path_source"] = {
        "source_page_id": "src-1",
        "display_e_flip": False,
    }
    params.update(copy.deepcopy(extra))
    return params


def _path_page(page_id: str, params: dict, source_id: str = "synth-path") -> PageRecord:
    return PageRecord(
        page_id=page_id,
        source_id=source_id,
        parent_page_id=None,
        page_kind=PATH_SLICE_PAGE_KIND,
        owner_plugin_id="probe.pages",
        title="路径切片",
        provenance={"params": copy.deepcopy(params)},
    )


def _compute(params: dict, volume: DataSnapshot, page_id="p-path"):
    page = _path_page(page_id, params)
    return compute_path_model(page, _VolumeDataStub(volume), PathSliceSampler())


def _calibrated_volume(base: DataSnapshot) -> DataSnapshot:
    """把 momentum 两轴同步缩放（步长保持相同）+ 能量轴平移定标的合成体积。"""
    return _volume_snapshot(
        x_values=np.arange(7, dtype=float) * 2.0,
        y_values=np.arange(5, dtype=float) * 2.0,
        e_values=np.arange(8, dtype=float) * 0.5 + 20.0,
        array=base.array,
        units="1/A",
    )


def _swap_path_snapshot(fx: CropFixture, view_id: str, page_id: str, snapshot: DataSnapshot) -> None:
    """只替换视图当前呈现快照（模拟来源定标后重算，不广播 page_updated 事件）。"""
    fx.surface(view_id)._snapshot = snapshot
    fx.data.set_snapshot(page_id, snapshot, view_id=None)
    fx.data.set_snapshot(page_id, snapshot, view_id=view_id)


def _make_fixture() -> CropFixture:
    fx = CropFixture(with_shell=True)
    provider = FakePageProvider(
        PATH_SLICE_PAGE_KIND,
        surface_kind="2d",
        model_factory=lambda page: fx.models.get(page.page_id),
        requires_source=True,
    )
    fx.pages_instance.context.contribute(EXT_PAGE_TYPES, provider)
    return fx


def _add_real_path_view(
    fx: CropFixture,
    view_id: str,
    page_id: str,
    *,
    params=None,
    volume=None,
    nodes=((0.0, 0.0, "P1"), (4.0, 0.0, "P2")),
):
    params = _path_params(nodes=nodes) if params is None else params
    volume = _volume_snapshot() if volume is None else volume
    snapshot, sample, _model, _meta = _compute(params, volume, page_id=page_id)
    page = fx.add_view(
        view_id,
        page_id,
        kind="2d",
        page_kind=PATH_SLICE_PAGE_KIND,
        snapshot=snapshot,
        surface_model=snapshot,
        params=params,
        source_id="synth-path",
    )
    return page, snapshot, sample, volume


# --------------------------------------------------------------------------- 可用性

class PathSliceAvailabilityTests(unittest.TestCase):
    def setUp(self):
        self.fx = _make_fixture()
        self.addCleanup(self.fx.close)
        self.items = {
            item.item_id: item
            for item in self.fx.kernel.contributions(EXT_UI_SLOTS)
            if item.item_id in (CROP_ANCHOR_ID, SELECTION_ANCHOR_ID, NEW_REGION_ITEM_ID)
        }

    def test_buttons_and_new_region_enabled_on_path_page_with_source(self):
        ctx_path = WorkspaceContext(
            view_kind="2d",
            page_kind=PATH_SLICE_PAGE_KIND,
            has_source=True,
            active_tool_ids=(SELECTION_TOOL_ID,),
        )
        ctx_nodata = WorkspaceContext(
            view_kind="2d",
            page_kind=PATH_SLICE_PAGE_KIND,
            has_source=False,
            active_tool_ids=(SELECTION_TOOL_ID,),
        )
        for item_id in (CROP_ANCHOR_ID, SELECTION_ANCHOR_ID, NEW_REGION_ITEM_ID):
            item = self.items[item_id]
            self.assertTrue(item.when.matches(ctx_path), item_id)
            self.assertTrue(item.enabled_when.matches(ctx_path), item_id)
            self.assertFalse(item.enabled_when.matches(ctx_nodata), item_id)
        self.assertTrue(crop_entry._croppable_page(ctx_path))
        self.assertFalse(crop_entry._croppable_page(ctx_nodata))

        path_page = _path_page("p-gate", _path_params())
        self.assertTrue(self.fx.manager._page_can_crop(path_page))
        no_source = replace(path_page, source_id=None)
        self.assertFalse(self.fx.manager._page_can_crop(no_source))
        self.assertFalse(self.fx.manager._page_can_crop(None))

    def test_path_page_tool_activates_and_records_sample_anchor(self):
        page, snapshot, _sample, _volume = _add_real_path_view(
            self.fx, "v-path-tool", "p-path-tool"
        )
        self.assertEqual(page.page_kind, PATH_SLICE_PAGE_KIND)
        self.assertTrue(self.fx.activate_tool("v-path-tool", CROP_TOOL_ID))
        draft = self.fx.manager.crop_controller.selection_for_page(page.page_id)
        self.assertIsNotNone(draft)
        self.assertEqual(tuple(draft.axes), ("X", "E"))
        self.assertEqual(draft.rotation_angle, 0.0)
        self.assertIsNotNone(draft.logical_bounds)
        self.fx.deactivate_tool("v-path-tool")

        self.assertTrue(self.fx.activate_tool("v-path-tool", SELECTION_TOOL_ID))
        entries = self.fx.manager.selection_controller.entries_for_page(page.page_id)
        self.assertEqual(len(entries), 1)
        box = entries[0].selection
        self.assertEqual(tuple(box.axes), ("X", "E"))
        self.assertEqual(box.rotation_angle, 0.0)
        self.assertIsNotNone(box.logical_bounds)
        self.assertEqual(snapshot.metadata["path_k_trim"], [0, snapshot.axes[0].values.size - 1])


# --------------------------------------------------------------------------- 专用上下文

class PathCropContextTests(unittest.TestCase):
    def test_build_path_crop_context_uses_page_grid_and_trim_window(self):
        k_full = [0.0, 0.5, 1.0, 1.5, 2.0]
        e_full = [10.0, 11.0, 12.0, 13.0]
        data = np.arange(20, dtype=float).reshape(5, 4)
        snapshot = _path_snapshot(
            k_full=k_full,
            e_full=e_full,
            data_k_e=data,
            k_trim=(1, 3),
            e_trim=(1, 2),
            e_flipped=True,
        )
        ctx = build_path_crop_context(snapshot)
        self.assertIsNotNone(ctx)
        self.assertEqual(ctx["view"], "2d")
        # 上下文数据是当前显示窗（k 1..3、E 1..2），按 (k, E) 组织。
        np.testing.assert_array_equal(ctx["data"], data[1:4, 1:3])
        np.testing.assert_allclose(ctx["coords"]["X"], k_full)
        np.testing.assert_allclose(ctx["coords"]["Y"], [0.0])
        np.testing.assert_allclose(ctx["coords"]["E"], e_full)
        self.assertEqual(ctx["full_shape"], (5, 1, 4))
        self.assertEqual(
            ctx["plot_axes"],
            {"x_key": "X", "y_key": "E", "x_label": "k", "y_label": "E"},
        )
        self.assertEqual(
            ctx["plot_logical_bounds"],
            {"x_low": 1, "x_up": 3, "y_low": 1, "y_up": 2},
        )
        self.assertEqual(ctx["data_bounds"], (1, 3, 0, 0, 1, 2))
        self.assertEqual(ctx["slice_info"], {"axis": 1, "index": 0})
        self.assertEqual(ctx["rotation_angle"], 0.0)
        self.assertTrue(ctx["e_flip"])
        self.assertFalse(ctx["crop_empty"])

    def test_build_path_crop_context_rejects_missing_grid_metadata(self):
        snapshot = _path_snapshot(
            k_full=[0, 1], e_full=[0, 1], data_k_e=np.ones((2, 2))
        )
        bare = replace(snapshot, metadata={})
        self.assertIsNone(build_path_crop_context(bare))
        self.assertIsNone(build_path_crop_context(None))

    def test_manager_path_context_ignores_source_full_axes(self):
        fx = _make_fixture()
        self.addCleanup(fx.close)
        k_full = [0.0, 1.0, 2.0, 3.0, 4.0]
        e_full = [0.0, 1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0]
        snap = _path_snapshot(
            k_full=k_full,
            e_full=e_full,
            data_k_e=np.arange(40, dtype=float).reshape(5, 8),
            k_trim=(1, 3),
            e_trim=(2, 5),
            page_id="p-ctx",
        )
        page = fx.add_view(
            "v-ctx",
            "p-ctx",
            kind="2d",
            page_kind=PATH_SLICE_PAGE_KIND,
            snapshot=snap,
            surface_model=snap,
            params=_path_params(nodes=((0.0, 0.0, "P1"), (4.0, 0.0, "P2"))),
            source_id="synth-path",
        )
        # 来源完整轴故意与路径页采样网格不同，路径上下文不得使用它。
        fx.data.set_axes(
            "synth-path",
            (
                AxisSpec("X", "kx", "1/A", np.arange(99, dtype=float), True, True),
                AxisSpec("Y", "ky", "1/A", np.arange(50, dtype=float), True, True),
                AxisSpec("E", "E", "eV", np.arange(77, dtype=float), True, True),
            ),
        )
        ctx = fx.manager._capture_context_for_page("v-ctx", page)
        self.assertIsNotNone(ctx)
        np.testing.assert_allclose(ctx["coords"]["X"], k_full)
        np.testing.assert_allclose(ctx["coords"]["E"], e_full)
        self.assertEqual(ctx["full_shape"], (5, 1, 8))
        self.assertEqual(ctx["plot_logical_bounds"]["x_low"], 1)
        self.assertEqual(ctx["plot_logical_bounds"]["x_up"], 3)
        self.assertEqual(ctx["plot_logical_bounds"]["y_low"], 2)
        self.assertEqual(ctx["plot_logical_bounds"]["y_up"], 5)
        self.assertEqual(ctx["rotation_angle"], 0.0)


# --------------------------------------------------------------------------- 裁剪 / 置空 / 重放

class PathCropReplayTests(unittest.TestCase):
    def _crop_region(self, bounds, logical_bounds, *, operation="crop"):
        return CropSelection(
            "2d",
            ("X", "E"),
            tuple(float(v) for v in bounds),
            operation=operation,
            rotation_angle=0.0,
            logical_bounds=tuple(int(v) for v in logical_bounds),
        ).to_dict()

    def test_path_crop_child_page_and_repeat_crop_are_sample_anchored(self):
        volume = _volume_snapshot(e_values=np.arange(8, dtype=float))
        params = _path_params()
        base_snapshot, _sample, _model, _meta = _compute(params, volume)
        self.assertEqual(tuple(base_snapshot.array.shape), (8, 5))
        k_full = list(base_snapshot.axes[0].values)
        e_full = list(base_snapshot.axes[1].values)

        first = self._crop_region(
            (k_full[1], k_full[3], e_full[2], e_full[5]), (1, 3, 2, 5)
        )
        parent_params = copy.deepcopy(params)
        parent_params["crop_regions"] = [first]
        parent_snapshot, _s, _m, _meta1 = _compute(parent_params, volume)
        self.assertEqual(tuple(parent_snapshot.array.shape), (4, 3))
        np.testing.assert_allclose(parent_snapshot.metadata["path_k_full"], k_full)
        np.testing.assert_allclose(parent_snapshot.metadata["path_e_full"], e_full)
        self.assertEqual(parent_snapshot.metadata["path_k_trim"], [1, 3])
        self.assertEqual(parent_snapshot.metadata["path_e_trim"], [2, 5])
        np.testing.assert_array_equal(
            parent_snapshot.array, base_snapshot.array[2:6, 1:4]
        )

        # 在已裁剪页的显示窗上再次裁剪（经上下文 capture_geometry 得到整页序号锚）。
        parent_page = _path_page("p-parent", parent_params)
        ctx = build_path_crop_context(parent_snapshot)
        self.assertIsNotNone(ctx)
        physical = (
            float(parent_snapshot.axes[0].values[0]),
            float(parent_snapshot.axes[0].values[1]),
            float(parent_snapshot.axes[1].values[0]),
            float(parent_snapshot.axes[1].values[1]),
        )
        second = capture_geometry(
            ctx,
            CropSelection("2d", ("X", "E"), physical),
            rotation_angle=0.0,
        )
        self.assertEqual(second.logical_bounds, (1, 2, 2, 3))
        self.assertEqual(second.rotation_angle, 0.0)
        child_params = copy.deepcopy(parent_params)
        child_params["crop_regions"] = [first, second.to_dict()]
        child_snapshot, _s, _m, _meta2 = _compute(child_params, volume, page_id="p-child")
        self.assertEqual(tuple(child_snapshot.array.shape), (2, 2))
        self.assertEqual(child_snapshot.metadata["path_k_trim"], [1, 2])
        self.assertEqual(child_snapshot.metadata["path_e_trim"], [2, 3])
        np.testing.assert_array_equal(
            child_snapshot.array, base_snapshot.array[2:4, 1:3]
        )
        del parent_page

    def test_erase_makes_snapshot_and_segment_rgba_blank(self):
        volume = _volume_snapshot()
        erase = self._crop_region(
            (2.0, 3.0, 3.0, 4.0), (2, 3, 3, 4), operation="erase"
        )
        params = _path_params(crop_regions=[erase])
        snapshot, sample, _model, _meta = _compute(params, volume)
        array = np.asarray(snapshot.array)
        self.assertEqual(tuple(array.shape), (8, 5))
        erased = np.zeros(array.shape, dtype=bool)
        erased[3:5, 2:4] = True
        self.assertTrue(bool(np.isnan(array[erased]).all()))
        self.assertTrue(bool(np.isfinite(array[~erased]).all()))
        # 分段强度同样写回 NaN；分段 RGBA 在置空处 alpha=0、color=0。
        self.assertTrue(bool(np.isnan(np.asarray(sample.intensity)[2:4, 3:5]).all()))
        enhancement = snapshot.metadata["enhancement"]
        alpha = np.asarray(enhancement["alpha"])
        color = np.asarray(enhancement["color"])
        self.assertEqual(tuple(alpha.shape), tuple(array.shape))
        self.assertTrue(bool((alpha[erased] == 0.0).all()))
        self.assertTrue(bool((color[erased] == 0.0).all()))
        self.assertTrue(bool((alpha[~erased] > 0.0).all()))

    def test_out_of_range_logical_bounds_are_clamped_with_log(self):
        volume = _volume_snapshot()
        region = self._crop_region(
            (2.0, 4.0, 1.0, 7.0), (2, 99, 1, 120), operation="crop"
        )
        params = _path_params(crop_regions=[region])
        with self.assertLogs("bandscope.builtin.slicing.path_pages", level="WARNING") as logs:
            snapshot, _s, _m, _meta = _compute(params, volume)
        self.assertTrue(any("夹持" in line for line in logs.output))
        self.assertEqual(snapshot.metadata["path_k_trim"], [2, 4])
        self.assertEqual(snapshot.metadata["path_e_trim"], [1, 7])
        self.assertEqual(tuple(snapshot.array.shape), (7, 3))

    def test_energy_and_momentum_calibration_keep_crop_on_same_samples(self):
        volume = _volume_snapshot()
        region = self._crop_region(
            (1.0, 2.0, 1.0, 2.0), (1, 2, 1, 2), operation="crop"
        )
        params = _path_params(crop_regions=[region])
        base_snapshot, _s, _m, _meta = _compute(params, volume)

        # 能量定标（仅 E 轴物理值变化）：同一逻辑 bounds 仍裁剪同一批能量采样。
        e_old = np.arange(8, dtype=float)
        e_new = e_old * 0.5 + 20.0
        energy_volume = _volume_snapshot(
            x_values=volume.axes[0].values,
            y_values=volume.axes[1].values,
            e_values=e_new,
            array=volume.array,
        )
        energy_snapshot, _s, _m, _meta = _compute(params, energy_volume)
        self.assertEqual(energy_snapshot.metadata["path_e_trim"], [1, 2])
        np.testing.assert_array_equal(energy_snapshot.array, base_snapshot.array)
        np.testing.assert_allclose(
            energy_snapshot.axes[1].values, e_new[1:3]
        )
        np.testing.assert_allclose(
            energy_snapshot.metadata["path_e_full"], e_new
        )

        # 均匀动量定标（两轴同一步长；路径节点按来源采样序号）：物理 k 改变、每段采样数不变，
        # 裁剪仍指向同一批路径采样。
        calibrated_volume = _volume_snapshot(
            x_values=np.arange(7, dtype=float) * 2.0 + 5.0,
            y_values=np.arange(5, dtype=float) * 2.0 + 5.0,
            e_values=np.arange(8, dtype=float),
            array=volume.array,
            units="1/A",
        )
        calibrated_snapshot, _s, _m, _meta = _compute(params, calibrated_volume)
        self.assertEqual(calibrated_snapshot.metadata["path_k_trim"], [1, 2])
        self.assertEqual(calibrated_snapshot.metadata["path_e_trim"], [1, 2])
        np.testing.assert_array_equal(calibrated_snapshot.array, base_snapshot.array)
        np.testing.assert_allclose(
            calibrated_snapshot.metadata["path_k_full"], [0.0, 2.0, 4.0, 6.0, 8.0]
        )
        self.assertFalse(
            np.allclose(
                calibrated_snapshot.metadata["path_k_full"],
                base_snapshot.metadata["path_k_full"],
            )
        )

    def test_momentum_calibration_sample_count_change_clamps_anchor(self):
        # 路径节点按来源采样序号；采样间距取两轴中位步长的较小值，段内采样数 = ceil(段长 / 间距) + 1。
        # 基础：X 步长 2、Y 步长 1（两轴有单位）→ 段长 8、间距 1 → 9 个采样。
        volume = _volume_snapshot(
            x_values=np.arange(7, dtype=float) * 2.0,
            y_values=np.arange(5, dtype=float),
            e_values=np.arange(8, dtype=float),
            units="1/A",
        )
        nodes = ((0.0, 0.0, "P1"), (4.0, 0.0, "P2"))
        region = self._crop_region(
            (12.0, 16.0, 0.0, 1.0), (6, 8, 0, 1), operation="crop"
        )
        params = _path_params(nodes=nodes, crop_regions=[region])
        base_snapshot, _s, _m, _meta = _compute(params, volume)
        self.assertEqual(len(base_snapshot.metadata["path_k_full"]), 9)
        self.assertEqual(base_snapshot.metadata["path_k_trim"], [6, 8])
        self.assertEqual(tuple(base_snapshot.array.shape), (2, 3))

        # 只把 X 步长定成 1（Y 不变）：段长 4、间距 1 → 5 个采样，旧序号 6..8 越界需夹持到 4。
        changed_volume = _volume_snapshot(
            x_values=np.arange(7, dtype=float),
            y_values=np.arange(5, dtype=float),
            e_values=np.arange(8, dtype=float),
            array=volume.array,
            units="1/A",
        )
        with self.assertLogs("bandscope.builtin.slicing.path_pages", level="WARNING") as logs:
            changed_snapshot, _s, _m, _meta = _compute(params, changed_volume)
        self.assertTrue(any("夹持" in line for line in logs.output))
        self.assertEqual(len(changed_snapshot.metadata["path_k_full"]), 5)
        self.assertEqual(changed_snapshot.metadata["path_k_trim"], [4, 4])
        self.assertEqual(tuple(changed_snapshot.array.shape), (2, 1))
        # 夹持后的窗口落在新网格最后一个采样上（与旧窗口末尾同一批来源采样）。
        np.testing.assert_array_equal(
            changed_snapshot.array, base_snapshot.array[:, 2:3]
        )


# --------------------------------------------------------------------------- 定标后参数与框选几何

class PathCalibrationGeometryTests(unittest.TestCase):
    def test_remap_geometry_params_maps_frozen_3d_regions_and_skips_path_2d(self):
        old = {
            "X": [0.0, 1.0, 2.0],
            "Y": [0.0, 1.0],
            "E": [0.0, 1.0, 2.0, 3.0],
        }
        new = {
            "X": [0.0, 2.0, 4.0],
            "Y": [0.0, 10.0],
            "E": [10.0, 20.0, 30.0, 40.0],
        }
        path_2d = {
            "view": "2d",
            "axes": ["X", "E"],
            "bounds": [0.0, 2.0, 10.0, 30.0],
            "logical_bounds": [0, 2, 0, 3],
            "rotation_angle": 0.0,
        }
        source_3d_region = {
            "view": "3d",
            "axes": ["X", "Y", "E"],
            "bounds": [0.0, 2.0, 0.0, 1.0, 0.0, 3.0],
        }
        path_source_region = {
            "view": "3d",
            "axes": ["X", "Y", "E"],
            "bounds": [0.0, 2.0, 0.0, 1.0, 0.0, 3.0],
        }
        params = {
            "crop_regions": [copy.deepcopy(path_2d)],
            "selections": [
                {"view": "2d", "axes": ["X", "E"], "bounds": [0.0, 2.0, 10.0, 30.0]}
            ],
            "source_3d": {
                "source_page_id": "src-3d",
                "crop_regions": [copy.deepcopy(source_3d_region)],
            },
            "path_source": {
                "source_page_id": "src-1",
                "crop_regions": [copy.deepcopy(path_source_region)],
            },
        }
        updates = page_geometry.remap_geometry_params(
            params, PATH_SLICE_PAGE_KIND, old, new
        )
        self.assertNotIn("crop_regions", updates)
        self.assertNotIn("selections", updates)
        expected = [0.0, 4.0, 0.0, 10.0, 10.0, 40.0]
        self.assertIn("source_3d", updates)
        self.assertIn("path_source", updates)
        np.testing.assert_allclose(
            updates["source_3d"]["crop_regions"][0]["bounds"], expected
        )
        np.testing.assert_allclose(
            updates["path_source"]["crop_regions"][0]["bounds"], expected
        )
        self.assertEqual(updates["source_3d"]["source_page_id"], "src-3d")
        self.assertEqual(updates["path_source"]["source_page_id"], "src-1")

    def test_energy_calibration_skips_path_2d_crop_horiz_axis(self):
        old = {"E": [0.0, 1.0, 2.0, 3.0], "X": [0.0, 1.0, 2.0], "Y": [0.0, 1.0]}
        new = {"E": [0.0, 2.0, 4.0, 8.0], "X": [0.0, 1.0, 2.0], "Y": [0.0, 1.0]}
        region = {
            "view": "2d",
            "axes": ["X", "E"],
            "bounds": [0.0, 2.0, 0.0, 3.0],
            "logical_bounds": [0, 2, 0, 3],
            "rotation_angle": 0.0,
        }
        nested = {
            "view": "3d",
            "axes": ["X", "Y", "E"],
            "bounds": [0.0, 2.0, 0.0, 1.0, 0.0, 3.0],
        }
        params = {
            "crop_regions": [copy.deepcopy(region)],
            "path_source": {"crop_regions": [copy.deepcopy(nested)]},
        }
        updates = page_geometry.remap_geometry_params(
            params, PATH_SLICE_PAGE_KIND, old, new
        )
        self.assertNotIn("crop_regions", updates)
        self.assertEqual(updates["path_source"]["crop_regions"][0]["bounds"][4:], [0.0, 8.0])

    def test_manager_remap_skips_path_page_and_page_update_rederives_bounds(self):
        fx = _make_fixture()
        self.addCleanup(fx.close)
        page, base_snapshot, _sample, _volume = _add_real_path_view(
            fx, "v-cal", "p-cal"
        )
        self.assertTrue(fx.activate_tool("v-cal", SELECTION_TOOL_ID))
        added = fx.shell.execute_command(
            COMMAND_ADD_SELECTION,
            view_id="v-cal",
            page_id=page.page_id,
            bounds=[1.0, 3.0, 2.0, 4.0],
        )
        self.assertTrue(added.ok, added.message)
        self.assertTrue(added.result["ok"], added.result)
        controller = fx.manager.selection_controller
        entry = controller.entry(controller.active_selection_id)
        self.assertIsNotNone(entry)
        self.assertEqual(entry.selection.logical_bounds, (1, 3, 2, 4))

        # 裁剪草稿同样记录序号锚。
        draft = CropSelection(
            "2d", ("X", "E"), (1.0, 2.0, 2.0, 3.0), rotation_angle=0.0
        )
        fx.manager.crop_controller.page_id = page.page_id
        fx.manager.crop_controller.set_selection(draft)
        captured_draft = fx.manager.crop_controller.selection_for_page(page.page_id)
        captured_draft = fx.manager._capture_path_selection(
            page,
            fx.manager._capture_context_for_page("v-cal", page),
            captured_draft,
            recompute_logical=True,
        )
        fx.manager.crop_controller.set_selection(captured_draft)
        self.assertEqual(captured_draft.logical_bounds, (1, 2, 2, 3))

        old_coords = {
            "X": np.arange(7, dtype=float).tolist(),
            "Y": np.arange(5, dtype=float).tolist(),
            "E": np.arange(8, dtype=float).tolist(),
        }
        new_coords = {
            "X": (np.arange(7, dtype=float) * 2.0 + 5.0).tolist(),
            "Y": np.arange(5, dtype=float).tolist(),
            "E": (np.arange(8, dtype=float) * 0.5 + 20.0).tolist(),
        }
        before_bounds = tuple(entry.selection.bounds)
        before_logical = entry.selection.logical_bounds
        remap = fx.manager.remap_page_geometry(
            [page.page_id], old_coords, new_coords
        )
        self.assertTrue(remap["ok"])
        self.assertEqual(remap["remapped"], 0)
        self.assertEqual(remap["cleared"], 0)
        self.assertEqual(controller.entry(entry.selection_id).selection.bounds, before_bounds)
        self.assertEqual(
            controller.entry(entry.selection_id).selection.logical_bounds, before_logical
        )
        self.assertEqual(
            fx.manager.crop_controller.selection_for_page(page.page_id).bounds,
            captured_draft.bounds,
        )
        service = fx.plugin._service
        revision_before = service.get_selection_snapshot(page.page_id)["revision"]
        service_remap = service.remap_selections(
            [page.page_id], old_coords, new_coords
        )
        self.assertTrue(service_remap["ok"])
        self.assertGreater(
            service_remap["revisions"][page.page_id], revision_before
        )

        # 来源定标后页面更新：路径坐标系变化，框选由 logical_bounds 重推物理边界。
        new_k = np.arange(5, dtype=float) * 2.0 + 10.0
        new_e = np.arange(8, dtype=float) * 0.5 + 20.0
        calibrated_snapshot = _path_snapshot(
            k_full=new_k,
            e_full=new_e,
            data_k_e=np.asarray(base_snapshot.array).T,
            k_trim=base_snapshot.metadata["path_k_trim"],
            e_trim=base_snapshot.metadata["path_e_trim"],
            page_id=page.page_id,
        )
        fx.surface("v-cal")._snapshot = calibrated_snapshot
        fx.manager.on_workspace_page_updated({"page_id": page.page_id})
        updated_entry = controller.entry(entry.selection_id)
        self.assertEqual(updated_entry.selection.logical_bounds, before_logical)
        np.testing.assert_allclose(
            updated_entry.selection.bounds,
            (
                float(new_k[1]),
                float(new_k[3]),
                float(new_e[2]),
                float(new_e[4]),
            ),
            rtol=0,
            atol=1e-12,
        )
        listed = fx.shell.execute_command(
            COMMAND_LIST_SELECTIONS, view_id="v-cal"
        )
        self.assertTrue(listed.ok, listed.message)
        listed_entries = list(listed.result.get("entries") or ())
        listed_entry = next(
            item
            for item in listed_entries
            if int(item["selection_id"]) == int(entry.selection_id)
        )
        np.testing.assert_allclose(
            listed_entry["selection"]["bounds"], updated_entry.selection.bounds
        )
        # 工具激活时另有一个默认选区；这里只核对带序号锚的那个选区的叠加层矩形。
        rects = [
            item for item in fx.layers("v-cal") if isinstance(item, Rect2D)
        ]
        anchored = [
            rect
            for rect in rects
            if abs(float(rect.x0) - float(new_k[1])) < 1e-9
            and abs(float(rect.x1) - float(new_k[3])) < 1e-9
        ]
        self.assertEqual(len(anchored), 1)
        self.assertAlmostEqual(anchored[0].x0, float(new_k[1]), places=12)
        self.assertAlmostEqual(anchored[0].x1, float(new_k[3]), places=12)


# --------------------------------------------------------------------------- 管理器裁剪子页

class PathManagerCropTests(unittest.TestCase):
    def test_manager_crop_creates_child_page_with_anchored_region(self):
        fx = _make_fixture()
        self.addCleanup(fx.close)
        page, base_snapshot, _sample, volume = _add_real_path_view(
            fx, "v-manager", "p-manager"
        )
        self.assertTrue(fx.activate_tool("v-manager", CROP_TOOL_ID))
        draft = CropSelection("2d", ("X", "E"), (1.0, 3.0, 2.0, 5.0))
        fx.manager.crop_controller.set_selection(draft)
        result = fx.manager.execute_crop("v-manager", "crop")
        self.assertTrue(result.ok, result.message)
        created = fx.workspace.create_calls[-1]
        self.assertEqual(created["page_kind"], PATH_SLICE_PAGE_KIND)
        self.assertEqual(created["parent_page_id"], page.page_id)
        self.assertTrue(created["title"].startswith("裁剪 - "))
        region = created["params"]["crop_regions"][-1]
        self.assertEqual(region["view"], "2d")
        self.assertEqual(tuple(region["axes"]), ("X", "E"))
        self.assertEqual(tuple(region["logical_bounds"]), (1, 3, 2, 5))
        self.assertEqual(region["rotation_angle"], 0.0)
        self.assertEqual(tuple(region["bounds"]), (1.0, 3.0, 2.0, 5.0))

        child_snapshot, _s, _m, _meta = _compute(
            created["params"], volume, page_id=created["page_id"]
        )
        np.testing.assert_array_equal(
            child_snapshot.array, base_snapshot.array[2:6, 1:4]
        )
        self.assertEqual(child_snapshot.metadata["path_k_trim"], [1, 3])
        self.assertEqual(child_snapshot.metadata["path_e_trim"], [2, 5])

    def test_manager_erase_creates_blank_child_page(self):
        fx = _make_fixture()
        self.addCleanup(fx.close)
        page, _base_snapshot, _sample, volume = _add_real_path_view(
            fx, "v-erase", "p-erase"
        )
        self.assertTrue(fx.activate_tool("v-erase", CROP_TOOL_ID))
        draft = CropSelection("2d", ("X", "E"), (2.0, 3.0, 3.0, 4.0))
        fx.manager.crop_controller.set_selection(draft)
        result = fx.manager.execute_crop("v-erase", "erase")
        self.assertTrue(result.ok, result.message)
        created = fx.workspace.create_calls[-1]
        self.assertEqual(created["parent_page_id"], page.page_id)
        self.assertTrue(created["title"].startswith("置空 - "))
        region = created["params"]["crop_regions"][-1]
        self.assertEqual(region["operation"], "erase")
        self.assertEqual(tuple(region["logical_bounds"]), (2, 3, 3, 4))
        child_snapshot, _s, _m, _meta = _compute(
            created["params"], volume, page_id=created["page_id"]
        )
        array = np.asarray(child_snapshot.array)
        self.assertTrue(bool(np.isnan(array[3:5, 2:4]).all()))
        alpha = np.asarray(child_snapshot.metadata["enhancement"]["alpha"])
        self.assertTrue(bool((alpha[3:5, 2:4] == 0.0).all()))


# --------------------------------------------------------------------------- 独立评审回归

class PathCropRegressionTests(unittest.TestCase):
    def test_build_path_crop_context_transposes_snapshot_mask_with_array(self):
        k_full = [0.0, 0.5, 1.0, 1.5, 2.0]
        e_full = [10.0, 11.0, 12.0, 13.0]
        data = np.arange(20, dtype=float).reshape(5, 4)
        snapshot = _path_snapshot(
            k_full=k_full,
            e_full=e_full,
            data_k_e=data,
            k_trim=(1, 3),
            e_trim=(1, 2),
        )
        # 快照数组是 (E, k) = (2, 3)；掩膜同向存储，上下文按 (k, E) 需同步转置。
        mask = np.array([[True, False, True], [True, True, True]], dtype=bool)
        ctx = build_path_crop_context(replace(snapshot, mask=mask))
        self.assertIsNotNone(ctx)
        spatial = ctx.get("spatial_valid_mask")
        self.assertIsNotNone(spatial)
        self.assertEqual(tuple(spatial.shape), (3, 2))
        np.testing.assert_array_equal(spatial, mask.T)
        self.assertFalse(ctx["crop_empty"])
        masked_empty = replace(snapshot, mask=np.zeros((2, 3), dtype=bool))
        ctx_empty = build_path_crop_context(masked_empty)
        self.assertIsNotNone(ctx_empty)
        self.assertTrue(ctx_empty["crop_empty"])

    def test_write_replayed_sample_intensity_shape_mismatch_logs_warning(self):
        volume = _volume_snapshot()
        snapshot, sample, _model, _meta = _compute(_path_params(), volume)
        e_count, k_count = np.asarray(snapshot.array).shape
        with self.assertLogs("bandscope.builtin.slicing.path_pages", level="WARNING") as logs:
            returned = _write_replayed_sample_intensity(
                sample, np.zeros((2, 2), dtype=float), (0, k_count - 1), (0, e_count - 1)
            )
        self.assertIs(returned, sample)
        self.assertTrue(any("写回路径页" in line for line in logs.output))

    def test_full_page_erase_manager_creates_blank_child_page(self):
        fx = _make_fixture()
        self.addCleanup(fx.close)
        page, base_snapshot, _sample, volume = _add_real_path_view(
            fx, "v-full-erase", "p-full-erase"
        )
        self.assertTrue(fx.activate_tool("v-full-erase", CROP_TOOL_ID))
        k_values = np.asarray(base_snapshot.axes[0].values, dtype=float)
        e_values = np.asarray(base_snapshot.axes[1].values, dtype=float)
        draft = CropSelection(
            "2d",
            ("X", "E"),
            (
                float(k_values[0]),
                float(k_values[-1]),
                float(e_values[0]),
                float(e_values[-1]),
            ),
        )
        fx.manager.crop_controller.set_selection(draft, notify=False)
        result = fx.manager.execute_crop("v-full-erase", "erase")
        self.assertTrue(result.ok, result.message)
        created = fx.workspace.create_calls[-1]
        region = created["params"]["crop_regions"][-1]
        self.assertEqual(region["operation"], "erase")
        self.assertEqual(
            tuple(region["logical_bounds"]),
            (0, int(k_values.size) - 1, 0, int(e_values.size) - 1),
        )
        child_snapshot, child_sample, _model, _meta = _compute(
            created["params"], volume, page_id=created["page_id"]
        )
        array = np.asarray(child_snapshot.array)
        self.assertEqual(tuple(array.shape), tuple(base_snapshot.array.shape))
        self.assertTrue(bool(np.isnan(array).all()))
        self.assertTrue(bool(np.isnan(np.asarray(child_sample.intensity)).all()))
        enhancement = child_snapshot.metadata["enhancement"]
        alpha = np.asarray(enhancement["alpha"])
        color = np.asarray(enhancement["color"])
        self.assertEqual(tuple(alpha.shape), tuple(array.shape))
        self.assertTrue(bool((alpha == 0.0).all()))
        self.assertTrue(bool((color == 0.0).all()))

    def test_erased_page_crop_rejected_and_erase_again_blank(self):
        volume = _volume_snapshot()
        base_params = _path_params()
        base_snapshot, _s, _m, _meta = _compute(base_params, volume)
        k_values = np.asarray(base_snapshot.axes[0].values, dtype=float)
        e_values = np.asarray(base_snapshot.axes[1].values, dtype=float)
        erase_region = CropSelection(
            "2d",
            ("X", "E"),
            (
                float(k_values[0]),
                float(k_values[-1]),
                float(e_values[0]),
                float(e_values[-1]),
            ),
            operation="erase",
            rotation_angle=0.0,
            logical_bounds=(0, int(k_values.size) - 1, 0, int(e_values.size) - 1),
        ).to_dict()
        parent_params = copy.deepcopy(base_params)
        parent_params["crop_regions"] = [erase_region]
        blank_snapshot, _s1, _m1, _meta1 = _compute(parent_params, volume)
        self.assertIsNotNone(blank_snapshot)
        self.assertTrue(bool(np.isnan(np.asarray(blank_snapshot.array)).all()))

        fx = _make_fixture()
        self.addCleanup(fx.close)
        fx.add_view(
            "v-blank",
            "p-blank",
            kind="2d",
            page_kind=PATH_SLICE_PAGE_KIND,
            snapshot=blank_snapshot,
            surface_model=blank_snapshot,
            params=parent_params,
            source_id="synth-path",
        )
        crop_box = CropSelection(
            "2d",
            ("X", "E"),
            (
                float(k_values[1]),
                float(k_values[2]),
                float(e_values[2]),
                float(e_values[3]),
            ),
        )
        before = len(fx.workspace.create_calls)
        rejected = fx.manager.execute_crop("v-blank", "crop", selection=crop_box)
        self.assertFalse(rejected.ok)
        self.assertEqual(rejected.message, "裁剪范围内没有有效数据。")
        self.assertEqual(len(fx.workspace.create_calls), before)

        erase_box = CropSelection(
            "2d",
            ("X", "E"),
            (
                float(k_values[1]),
                float(k_values[2]),
                float(e_values[3]),
                float(e_values[4]),
            ),
        )
        erased = fx.manager.execute_crop("v-blank", "erase", selection=erase_box)
        self.assertTrue(erased.ok, erased.message)
        created = fx.workspace.create_calls[-1]
        self.assertEqual(len(created["params"]["crop_regions"]), 2)
        child_snapshot, child_sample, _model, _meta2 = _compute(
            created["params"], volume, page_id=created["page_id"]
        )
        self.assertTrue(bool(np.isnan(np.asarray(child_snapshot.array)).all()))
        self.assertTrue(bool(np.isnan(np.asarray(child_sample.intensity)).all()))
        enhancement = child_snapshot.metadata["enhancement"]
        self.assertTrue(bool((np.asarray(enhancement["alpha"]) == 0.0).all()))
        self.assertTrue(bool((np.asarray(enhancement["color"]) == 0.0).all()))

    def test_temporary_draft_commit_after_calibration_keeps_anchor(self):
        fx = _make_fixture()
        self.addCleanup(fx.close)
        page, _base_snapshot, _sample, volume = _add_real_path_view(
            fx, "v-draft-cal", "p-draft-cal"
        )
        added = fx.shell.execute_command(
            COMMAND_DRAFT_SELECTIONS,
            view_id="v-draft-cal",
            page_id=page.page_id,
            op="add",
            bounds=[1.0, 3.0, 2.0, 4.0],
            name="Z1",
        )
        self.assertTrue(added.ok, added.message)
        self.assertTrue(added.result["ok"], added.result)
        draft_entries = list(fx.manager._draft_store().entries_for_page(page.page_id))
        self.assertEqual(len(draft_entries), 1)
        self.assertEqual(draft_entries[0].selection.logical_bounds, (1, 3, 2, 4))

        calibrated_snapshot, _s, _m, _meta = _compute(
            _path_params(), _calibrated_volume(volume), page_id=page.page_id
        )
        new_k = np.asarray(calibrated_snapshot.metadata["path_k_full"], dtype=float)
        new_e = np.asarray(calibrated_snapshot.metadata["path_e_full"], dtype=float)
        _swap_path_snapshot(fx, "v-draft-cal", page.page_id, calibrated_snapshot)
        fx.manager.on_workspace_page_updated({"page_id": page.page_id})
        draft_entry = fx.manager._draft_store().entries_for_page(page.page_id)[0]
        self.assertEqual(draft_entry.selection.logical_bounds, (1, 3, 2, 4))
        np.testing.assert_allclose(
            draft_entry.selection.bounds,
            (new_k[1], new_k[3], new_e[2], new_e[4]),
            rtol=0,
            atol=1e-12,
        )

        committed = fx.shell.execute_command(
            COMMAND_COMMIT_DRAFT_SELECTIONS,
            view_id="v-draft-cal",
            page_id=page.page_id,
        )
        self.assertTrue(committed.ok, committed.message)
        self.assertTrue(committed.result["ok"], committed.result)
        formal = fx.manager.selection_controller.entry(committed.result["selection_id"])
        self.assertIsNotNone(formal)
        self.assertEqual(formal.selection.logical_bounds, (1, 3, 2, 4))
        np.testing.assert_allclose(
            formal.selection.bounds,
            (new_k[1], new_k[3], new_e[2], new_e[4]),
            rtol=0,
            atol=1e-12,
        )
        self.assertEqual(
            list(fx.manager._draft_store().entries_for_page(page.page_id)), []
        )

    def test_execute_crop_uses_current_snapshot_without_page_updated(self):
        fx = _make_fixture()
        self.addCleanup(fx.close)
        page, _base_snapshot, _sample, volume = _add_real_path_view(
            fx, "v-crop-nocal", "p-crop-nocal"
        )
        self.assertTrue(fx.activate_tool("v-crop-nocal", CROP_TOOL_ID))
        base_context = fx.manager._capture_context_for_page("v-crop-nocal", page)
        draft = CropSelection("2d", ("X", "E"), (1.0, 3.0, 2.0, 5.0))
        anchored = fx.manager._capture_path_selection(
            page, base_context, draft, recompute_logical=True
        )
        self.assertEqual(anchored.logical_bounds, (1, 3, 2, 5))
        fx.manager.crop_controller.set_selection(anchored, notify=False)

        calibrated_volume = _calibrated_volume(volume)
        calibrated_snapshot, _s, _m, _meta = _compute(
            _path_params(), calibrated_volume, page_id=page.page_id
        )
        new_k = np.asarray(calibrated_snapshot.metadata["path_k_full"], dtype=float)
        new_e = np.asarray(calibrated_snapshot.metadata["path_e_full"], dtype=float)
        _swap_path_snapshot(fx, "v-crop-nocal", page.page_id, calibrated_snapshot)
        # 不调用 on_workspace_page_updated，直接执行裁剪：动作路径必须使用当前快照。
        result = fx.manager.execute_crop("v-crop-nocal", "crop")
        self.assertTrue(result.ok, result.message)
        created = fx.workspace.create_calls[-1]
        region = created["params"]["crop_regions"][-1]
        self.assertEqual(tuple(region["logical_bounds"]), (1, 3, 2, 5))
        np.testing.assert_allclose(
            region["bounds"],
            (new_k[1], new_k[3], new_e[2], new_e[5]),
            rtol=0,
            atol=1e-12,
        )
        stale_draft = fx.manager.crop_controller.selection_for_page(page.page_id)
        self.assertIsNotNone(stale_draft)
        np.testing.assert_allclose(
            stale_draft.bounds,
            (new_k[1], new_k[3], new_e[2], new_e[5]),
            rtol=0,
            atol=1e-12,
        )
        child_snapshot, _cs, _cm, _cmeta = _compute(
            created["params"], calibrated_volume, page_id=created["page_id"]
        )
        self.assertEqual(child_snapshot.metadata["path_k_trim"], [1, 3])
        self.assertEqual(child_snapshot.metadata["path_e_trim"], [2, 5])
        self.assertEqual(tuple(child_snapshot.array.shape), (4, 3))

    def test_add_selection_after_calibration_without_event_uses_current_snapshot(self):
        fx = _make_fixture()
        self.addCleanup(fx.close)
        page, _base_snapshot, _sample, volume = _add_real_path_view(
            fx, "v-add-cal", "p-add-cal"
        )
        self.assertTrue(fx.activate_tool("v-add-cal", SELECTION_TOOL_ID))
        calibrated_snapshot, _s, _m, _meta = _compute(
            _path_params(), _calibrated_volume(volume), page_id=page.page_id
        )
        new_k = np.asarray(calibrated_snapshot.axes[0].values, dtype=float)
        new_e = np.asarray(calibrated_snapshot.axes[1].values, dtype=float)
        _swap_path_snapshot(fx, "v-add-cal", page.page_id, calibrated_snapshot)
        added = fx.shell.execute_command(
            COMMAND_ADD_SELECTION,
            view_id="v-add-cal",
            page_id=page.page_id,
            bounds=[
                float(new_k[1]),
                float(new_k[3]),
                float(new_e[2]),
                float(new_e[4]),
            ],
        )
        self.assertTrue(added.ok, added.message)
        self.assertTrue(added.result["ok"], added.result)
        entry = fx.manager.selection_controller.entry(added.result["selection_id"])
        self.assertIsNotNone(entry)
        self.assertEqual(entry.selection.logical_bounds, (1, 3, 2, 4))
        np.testing.assert_allclose(
            entry.selection.bounds,
            (new_k[1], new_k[3], new_e[2], new_e[4]),
            rtol=0,
            atol=1e-12,
        )

    def test_popup_edit_recomputes_anchor_with_current_snapshot(self):
        fx = _make_fixture()
        self.addCleanup(fx.close)
        page, _base_snapshot, _sample, volume = _add_real_path_view(
            fx, "v-popup", "p-popup"
        )
        self.assertTrue(fx.activate_tool("v-popup", CROP_TOOL_ID))
        crop = fx.manager.crop_controller
        base_context = fx.manager._capture_context_for_page("v-popup", page)
        anchored = fx.manager._capture_path_selection(
            page,
            base_context,
            CropSelection("2d", ("X", "E"), (1.0, 3.0, 2.0, 5.0)),
            recompute_logical=True,
        )
        self.assertEqual(anchored.logical_bounds, (1, 3, 2, 5))
        crop.set_selection(anchored, notify=False)

        calibrated_snapshot, _s, _m, _meta = _compute(
            _path_params(), _calibrated_volume(volume), page_id=page.page_id
        )
        new_k = np.asarray(calibrated_snapshot.metadata["path_k_full"], dtype=float)
        new_e = np.asarray(calibrated_snapshot.metadata["path_e_full"], dtype=float)
        _swap_path_snapshot(fx, "v-popup", page.page_id, calibrated_snapshot)
        popup = crop.popup
        for edit, value in zip(
            popup.edits[:4],
            (
                float(new_k[0]),
                float(new_k[3]),
                float(new_e[1]),
                float(new_e[4]),
            ),
        ):
            edit.setText(repr(value))
        popup.edited.emit()
        edited = crop.selection_for_page(page.page_id)
        self.assertEqual(edited.logical_bounds, (0, 3, 1, 4))
        np.testing.assert_allclose(
            edited.bounds,
            (new_k[0], new_k[3], new_e[1], new_e[4]),
            rtol=0,
            atol=1e-12,
        )

    def test_focus_and_tool_activation_normalize_temporary_drafts(self):
        fx = _make_fixture()
        self.addCleanup(fx.close)
        page, _base_snapshot, _sample, volume = _add_real_path_view(
            fx, "v-focus", "p-focus"
        )
        added = fx.shell.execute_command(
            COMMAND_DRAFT_SELECTIONS,
            view_id="v-focus",
            page_id=page.page_id,
            op="add",
            bounds=[1.0, 3.0, 2.0, 4.0],
        )
        self.assertTrue(added.ok, added.message)
        self.assertTrue(added.result["ok"], added.result)
        calibrated_1_snapshot, _s1, _m1, _meta1 = _compute(
            _path_params(), _calibrated_volume(volume), page_id=page.page_id
        )
        new_k_1 = np.asarray(calibrated_1_snapshot.metadata["path_k_full"], dtype=float)
        new_e_1 = np.asarray(calibrated_1_snapshot.metadata["path_e_full"], dtype=float)
        _swap_path_snapshot(fx, "v-focus", page.page_id, calibrated_1_snapshot)
        fx.manager.on_workspace_focus_changed(
            {"view_id": "v-focus", "page_id": page.page_id}
        )
        entry = fx.manager._draft_store().entries_for_page(page.page_id)[0]
        self.assertEqual(entry.selection.logical_bounds, (1, 3, 2, 4))
        np.testing.assert_allclose(
            entry.selection.bounds,
            (new_k_1[1], new_k_1[3], new_e_1[2], new_e_1[4]),
            rtol=0,
            atol=1e-12,
        )

        # 再次定标且不发 page_updated：工具激活时也归一化临时草稿。
        calibrated_2_volume = _volume_snapshot(
            x_values=np.arange(7, dtype=float) * 3.0,
            y_values=np.arange(5, dtype=float) * 3.0,
            e_values=np.arange(8, dtype=float) * 0.25 + 30.0,
            array=volume.array,
            units="1/A",
        )
        calibrated_2_snapshot, _s2, _m2, _meta2 = _compute(
            _path_params(), calibrated_2_volume, page_id=page.page_id
        )
        new_k_2 = np.asarray(calibrated_2_snapshot.metadata["path_k_full"], dtype=float)
        new_e_2 = np.asarray(calibrated_2_snapshot.metadata["path_e_full"], dtype=float)
        _swap_path_snapshot(fx, "v-focus", page.page_id, calibrated_2_snapshot)
        self.assertTrue(fx.activate_tool("v-focus", CROP_TOOL_ID))
        entry = fx.manager._draft_store().entries_for_page(page.page_id)[0]
        self.assertEqual(entry.selection.logical_bounds, (1, 3, 2, 4))
        np.testing.assert_allclose(
            entry.selection.bounds,
            (new_k_2[1], new_k_2[3], new_e_2[2], new_e_2[4]),
            rtol=0,
            atol=1e-12,
        )

    def test_clear_remap_clears_path_page_memory_state(self):
        fx = _make_fixture()
        self.addCleanup(fx.close)
        page, _base_snapshot, _sample, _volume = _add_real_path_view(
            fx, "v-clear", "p-clear"
        )
        self.assertTrue(fx.activate_tool("v-clear", CROP_TOOL_ID))
        self.assertIsNotNone(fx.manager.crop_controller.selection_for_page(page.page_id))
        self.assertTrue(fx.activate_tool("v-clear", SELECTION_TOOL_ID))
        self.assertTrue(
            tuple(fx.manager.selection_controller.entries_for_page(page.page_id))
        )
        draft = fx.shell.execute_command(
            COMMAND_DRAFT_SELECTIONS,
            view_id="v-clear",
            page_id=page.page_id,
            op="add",
            bounds=[1.0, 2.0, 2.0, 3.0],
        )
        self.assertTrue(draft.ok, draft.message)
        self.assertTrue(draft.result["ok"], draft.result)
        self.assertTrue(tuple(fx.manager._draft_store().entries_for_page(page.page_id)))

        service = fx.plugin._service
        result = service.remap_selections([page.page_id], {}, {}, clear=True)
        self.assertTrue(result["ok"], result)
        self.assertIsNone(fx.manager.crop_controller.selection_for_page(page.page_id))
        self.assertEqual(
            tuple(fx.manager.selection_controller.entries_for_page(page.page_id)), ()
        )
        self.assertEqual(
            tuple(fx.manager._draft_store().entries_for_page(page.page_id)), ()
        )
        self.assertGreaterEqual(int(result["cleared"]), 3)

    def test_single_sample_anchor_kept_without_clamp_warning(self):
        fx = _make_fixture()
        self.addCleanup(fx.close)
        page, _base_snapshot, _sample, _volume = _add_real_path_view(
            fx, "v-single", "p-single"
        )
        self.assertTrue(fx.activate_tool("v-single", SELECTION_TOOL_ID))
        context = fx.manager._capture_context_for_page("v-single", page)
        k_full = np.asarray(context["coords"]["X"], dtype=float)
        e_full = np.asarray(context["coords"]["E"], dtype=float)
        self.assertEqual((k_full.size, e_full.size), (5, 8))
        controller = fx.manager.selection_controller
        selection_id = controller.active_selection_id
        single = CropSelection(
            "2d",
            ("X", "E"),
            (
                float(k_full[2]) - 1e-6,
                float(k_full[2]) + 1e-6,
                float(e_full[1]) - 1e-6,
                float(e_full[1]) + 1e-6,
            ),
            rotation_angle=0.0,
            logical_bounds=(2, 2, 1, 1),
        )
        self.assertTrue(controller.update_selection(selection_id, single, notify=False))
        with mock.patch.object(fx.manager.logger, "warning") as warning:
            fx.manager.on_workspace_page_updated({"page_id": page.page_id})
            warning.assert_not_called()
        updated = controller.entry(selection_id).selection
        self.assertEqual(updated.logical_bounds, (2, 2, 1, 1))
        np.testing.assert_allclose(updated.bounds, single.bounds, rtol=0, atol=1e-12)

    def test_remap_geometry_params_maps_unanchored_historical_path_e_bounds(self):
        old = {
            "X": [0.0, 1.0, 2.0],
            "Y": [0.0, 1.0],
            "E": [0.0, 1.0, 2.0, 3.0],
        }
        new = {
            "X": [0.0, 2.0, 4.0],
            "Y": [0.0, 10.0],
            "E": [10.0, 20.0, 30.0, 40.0],
        }
        historical = {
            "view": "2d",
            "axes": ["K", "E"],
            "bounds": [0.5, 2.0, 1.0, 3.0],
            "rotation_angle": 0.0,
        }
        anchored = {
            "view": "2d",
            "axes": ["K", "E"],
            "bounds": [0.5, 2.0, 1.0, 3.0],
            "logical_bounds": [0, 2, 1, 3],
            "rotation_angle": 0.0,
        }
        params = {
            "crop_regions": [copy.deepcopy(historical), copy.deepcopy(anchored)]
        }
        updates = page_geometry.remap_geometry_params(
            params, PATH_SLICE_PAGE_KIND, old, new
        )
        self.assertIn("crop_regions", updates)
        updated = updates["crop_regions"]
        self.assertEqual(tuple(updated[0]["axes"]), ("K", "E"))
        np.testing.assert_allclose(updated[0]["bounds"][:2], [0.5, 2.0])
        np.testing.assert_allclose(updated[0]["bounds"][2:], [20.0, 40.0])
        np.testing.assert_allclose(updated[1]["bounds"], [0.5, 2.0, 1.0, 3.0])
        self.assertEqual(updated[1]["logical_bounds"], [0, 2, 1, 3])

    def test_remap_geometry_params_skips_path_axis_domain_and_checks_interval_key(self):
        old = {
            "X": [0.0, 1.0, 2.0],
            "Y": [0.0, 1.0],
            "E": [0.0, 1.0, 2.0, 3.0],
        }
        new = {
            "X": [0.0, 2.0, 4.0],
            "Y": [0.0, 10.0],
            "E": [10.0, 20.0, 30.0, 40.0],
        }
        params = {
            "axis_domain": {"minimum": 0.0, "maximum": 2.0},
            "axis_interval": {"axis_key": "X", "minimum": 0.0, "maximum": 2.0},
            "selections": [
                {"view": "2d", "axes": ["X", "E"], "bounds": [0.0, 2.0, 0.0, 3.0]}
            ],
        }
        updates = page_geometry.remap_geometry_params(
            params, PATH_SLICE_PAGE_KIND, old, new
        )
        self.assertNotIn("axis_domain", updates)
        self.assertIn("axis_interval", updates)
        np.testing.assert_allclose(updates["axis_interval"]["minimum"], 0.0)
        np.testing.assert_allclose(updates["axis_interval"]["maximum"], 4.0)
        self.assertNotIn("selections", updates)
        e_updates = page_geometry.remap_geometry_params(
            {
                "axis_interval": {
                    "axis_key": "E",
                    "minimum": 1.0,
                    "maximum": 3.0,
                }
            },
            PATH_SLICE_PAGE_KIND,
            old,
            new,
        )
        np.testing.assert_allclose(
            e_updates["axis_interval"]["minimum"], 20.0
        )
        np.testing.assert_allclose(
            e_updates["axis_interval"]["maximum"], 40.0
        )
        for interval in (
            {"minimum": 0.0, "maximum": 2.0},
            {"axis_key": "T", "minimum": 0.0, "maximum": 2.0},
            {"axis_key": "delay", "minimum": 0.0, "maximum": 2.0},
        ):
            skipped = page_geometry.remap_geometry_params(
                {"axis_interval": dict(interval)}, PATH_SLICE_PAGE_KIND, old, new
            )
            self.assertNotIn("axis_interval", skipped)


    def test_gesture_press_refreshes_path_context_after_calibration_without_event(self):
        fx = _make_fixture()
        self.addCleanup(fx.close)
        page, _base_snapshot, _sample, volume = _add_real_path_view(
            fx, "v-drag", "p-drag"
        )
        self.assertTrue(fx.activate_tool("v-drag", CROP_TOOL_ID))
        base_context = fx.manager._capture_context_for_page("v-drag", page)
        old_k = np.asarray(base_context["coords"]["X"], dtype=float)
        old_e = np.asarray(base_context["coords"]["E"], dtype=float)
        draft = CropSelection(
            "2d",
            ("X", "E"),
            (float(old_k[1]), float(old_k[4]), float(old_e[2]), float(old_e[5])),
            rotation_angle=0.0,
            logical_bounds=(1, 4, 2, 5),
        )
        fx.manager.crop_controller.set_selection(draft, notify=False)

        # 只做动量定标（两轴同步缩放，步长相同），能量轴不变；不发 page_updated。
        momentum_volume = _volume_snapshot(
            x_values=np.arange(7, dtype=float) * 2.0,
            y_values=np.arange(5, dtype=float) * 2.0,
            e_values=np.arange(8, dtype=float),
            array=volume.array,
            units="1/A",
        )
        calibrated_snapshot, _s, _m, _meta = _compute(
            _path_params(), momentum_volume, page_id=page.page_id
        )
        new_k = np.asarray(calibrated_snapshot.metadata["path_k_full"], dtype=float)
        new_e = np.asarray(calibrated_snapshot.metadata["path_e_full"], dtype=float)
        np.testing.assert_allclose(new_k, [0.0, 2.0, 4.0, 6.0, 8.0])
        self.assertEqual(new_e.size, 8)
        _swap_path_snapshot(fx, "v-drag", page.page_id, calibrated_snapshot)

        press = fx.pointer_2d(
            "v-drag",
            page.page_id,
            "press",
            data_xy=(float(new_k[4]), float(new_e[5])),
            viewport_xy=(220.0, 120.0),
            hit_handle_id="crop_selection:crop:handle:x1y1",
        )
        self.assertIs(fx.dispatch("v-drag", press), EventAction.CONSUME)
        move = fx.pointer_2d(
            "v-drag",
            page.page_id,
            "move",
            data_xy=(float(new_k[3]), float(new_e[4])),
            viewport_xy=(190.0, 90.0),
            button="none",
        )
        self.assertIs(fx.dispatch("v-drag", move), EventAction.CONSUME)
        release = fx.pointer_2d(
            "v-drag",
            page.page_id,
            "release",
            data_xy=(float(new_k[3]), float(new_e[4])),
            viewport_xy=(190.0, 90.0),
        )
        self.assertIs(fx.dispatch("v-drag", release), EventAction.CONSUME)

        dragged = fx.manager.crop_controller.selection_for_page(page.page_id)
        self.assertIsNotNone(dragged)
        self.assertEqual(dragged.logical_bounds, (1, 3, 2, 4))
        np.testing.assert_allclose(
            dragged.bounds,
            (new_k[1], new_k[3], new_e[2], new_e[4]),
            rtol=0,
            atol=1e-12,
        )
        result = fx.manager.execute_crop("v-drag", "crop")
        self.assertTrue(result.ok, result.message)
        created = fx.workspace.create_calls[-1]
        region = created["params"]["crop_regions"][-1]
        self.assertEqual(tuple(region["logical_bounds"]), (1, 3, 2, 4))
        np.testing.assert_allclose(
            region["bounds"],
            (new_k[1], new_k[3], new_e[2], new_e[4]),
            rtol=0,
            atol=1e-12,
        )

    def test_selection_popup_edit_republishes_consistent_anchor_state(self):
        fx = _make_fixture()
        self.addCleanup(fx.close)
        page, _snap, _sample, _volume = _add_real_path_view(
            fx, "v-pop-sel", "p-pop-sel"
        )
        self.assertTrue(fx.activate_tool("v-pop-sel", SELECTION_TOOL_ID))
        controller = fx.manager.selection_controller
        context = fx.manager._capture_context_for_page("v-pop-sel", page)
        k_full = np.asarray(context["coords"]["X"], dtype=float)
        e_full = np.asarray(context["coords"]["E"], dtype=float)
        selection_id = controller.active_selection_id
        start = CropSelection(
            "2d",
            ("X", "E"),
            (float(k_full[1]), float(k_full[3]), float(e_full[2]), float(e_full[4])),
            rotation_angle=0.0,
            logical_bounds=(1, 3, 2, 4),
        )
        self.assertTrue(controller.update_selection(selection_id, start, notify=False))
        new_bounds = (
            float(k_full[0]),
            float(k_full[2]),
            float(e_full[1]),
            float(e_full[3]),
        )
        popup = controller.popup
        for edit, value in zip(popup.edits[:4], new_bounds):
            edit.setText(repr(value))
        popup.edited.emit()

        events = fx.kernel.events(EVENT_SELECTION_CHANGED)
        self.assertTrue(events)
        last_selection = events[-1][1]["selection"]
        self.assertEqual(tuple(last_selection["logical_bounds"]), (0, 2, 1, 3))
        entry = controller.entry(selection_id)
        self.assertEqual(entry.selection.logical_bounds, (0, 2, 1, 3))
        np.testing.assert_allclose(entry.selection.bounds, new_bounds, rtol=0, atol=1e-12)
        derived = fx.manager._derive_path_selection_from_logical(
            page, context, entry.selection
        )
        self.assertIsNotNone(derived)
        self.assertEqual(tuple(last_selection["logical_bounds"]), (0, 2, 1, 3))
        np.testing.assert_allclose(
            last_selection["bounds"], derived.bounds, rtol=0, atol=1e-12
        )
        listed = fx.shell.execute_command(
            COMMAND_LIST_SELECTIONS, view_id="v-pop-sel"
        )
        self.assertTrue(listed.ok, listed.message)
        listed_entry = next(
            item
            for item in listed.result["entries"]
            if int(item["selection_id"]) == int(selection_id)
        )
        self.assertEqual(tuple(listed_entry["selection"]["logical_bounds"]), (0, 2, 1, 3))
        np.testing.assert_allclose(
            listed_entry["selection"]["bounds"], derived.bounds, rtol=0, atol=1e-12
        )

    def test_crop_popup_edit_republishes_consistent_anchor_state(self):
        fx = _make_fixture()
        self.addCleanup(fx.close)
        page, _snap, _sample, _volume = _add_real_path_view(
            fx, "v-pop-crop", "p-pop-crop"
        )
        self.assertTrue(fx.activate_tool("v-pop-crop", CROP_TOOL_ID))
        crop = fx.manager.crop_controller
        context = fx.manager._capture_context_for_page("v-pop-crop", page)
        k_full = np.asarray(context["coords"]["X"], dtype=float)
        e_full = np.asarray(context["coords"]["E"], dtype=float)
        start = CropSelection(
            "2d",
            ("X", "E"),
            (float(k_full[1]), float(k_full[3]), float(e_full[2]), float(e_full[4])),
            rotation_angle=0.0,
            logical_bounds=(1, 3, 2, 4),
        )
        crop.set_selection(start, notify=False)
        new_bounds = (
            float(k_full[0]),
            float(k_full[2]),
            float(e_full[1]),
            float(e_full[3]),
        )
        popup = crop.popup
        for edit, value in zip(popup.edits[:4], new_bounds):
            edit.setText(repr(value))
        popup.edited.emit()

        events = fx.kernel.events(EVENT_DRAFT_CHANGED)
        self.assertTrue(events)
        last_selection = events[-1][1]["selection"]
        self.assertEqual(tuple(last_selection["logical_bounds"]), (0, 2, 1, 3))
        draft = crop.selection_for_page(page.page_id)
        self.assertIsNotNone(draft)
        self.assertEqual(draft.logical_bounds, (0, 2, 1, 3))
        np.testing.assert_allclose(draft.bounds, new_bounds, rtol=0, atol=1e-12)
        derived = fx.manager._derive_path_selection_from_logical(page, context, draft)
        self.assertIsNotNone(derived)
        np.testing.assert_allclose(
            last_selection["bounds"], derived.bounds, rtol=0, atol=1e-12
        )

    def test_restore_draft_store_preserves_ids_names_and_active_after_clear(self):
        fx = _make_fixture()
        self.addCleanup(fx.close)
        page, _snap, _sample, _volume = _add_real_path_view(
            fx, "v-restore", "p-restore"
        )
        for name, bounds in (
            ("A", [1.0, 2.0, 2.0, 3.0]),
            ("B", [1.0, 2.0, 2.0, 3.0]),
            ("C", [0.0, 1.0, 1.0, 2.0]),
        ):
            added = fx.shell.execute_command(
                COMMAND_DRAFT_SELECTIONS,
                view_id="v-restore",
                page_id=page.page_id,
                op="add",
                bounds=bounds,
                name=name,
            )
            self.assertTrue(added.ok, added.message)
            self.assertTrue(added.result["ok"], added.result)
        removed = fx.shell.execute_command(
            COMMAND_DRAFT_SELECTIONS,
            view_id="v-restore",
            page_id=page.page_id,
            op="remove",
            selection_id=1,
        )
        self.assertTrue(removed.result["ok"], removed.result)
        activated = fx.shell.execute_command(
            COMMAND_DRAFT_SELECTIONS,
            view_id="v-restore",
            page_id=page.page_id,
            op="activate",
            selection_id=2,
        )
        self.assertTrue(activated.result["ok"], activated.result)
        store = fx.manager._draft_store()
        before_entries = [
            (int(entry.selection_id), str(entry.name), entry.selection)
            for entry in store.entries_for_page(page.page_id)
        ]
        self.assertEqual(
            [(sid, name) for sid, name, _selection in before_entries],
            [(2, "B"), (3, "C")],
        )
        self.assertEqual(store.active_id(page.page_id), 2)

        cleared = fx.manager.remap_page_geometry([page.page_id], {}, {}, clear=True)
        self.assertTrue(cleared["ok"], cleared)
        self.assertEqual(tuple(store.entries_for_page(page.page_id)), ())
        self.assertIsNone(store.active_id(page.page_id))
        restored = fx.manager.restore_page_geometry(cleared["snapshot"])
        self.assertTrue(restored["ok"])
        after_entries = [
            (int(entry.selection_id), str(entry.name), entry.selection)
            for entry in store.entries_for_page(page.page_id)
        ]
        self.assertEqual(
            [(sid, name) for sid, name, _selection in after_entries],
            [(2, "B"), (3, "C")],
        )
        self.assertEqual(store.active_id(page.page_id), 2)
        self.assertEqual(
            store.entry(page.page_id, store.active_id(page.page_id)).name, "B"
        )
        self.assertEqual(after_entries, before_entries)
        listed = fx.shell.execute_command(
            COMMAND_DRAFT_SELECTIONS,
            view_id="v-restore",
            page_id=page.page_id,
            op="list",
        )
        self.assertEqual(listed.result["active_id"], 2)
        self.assertEqual(
            [int(entry["selection_id"]) for entry in listed.result["entries"]],
            [2, 3],
        )
        self.assertEqual(
            [entry["name"] for entry in listed.result["entries"]], ["B", "C"]
        )

    def test_remap_on_error_clear_snapshot_restores_draft_store_ids(self):
        fx = _make_fixture()
        self.addCleanup(fx.close)
        page = fx.add_map_view("v-rb", "p-rb")
        for name, bounds in (
            ("A", [1.0, 2.0, 20.0, 30.0]),
            ("B", [2.0, 3.0, 20.0, 30.0]),
            ("C", [3.0, 4.0, 20.0, 30.0]),
        ):
            added = fx.shell.execute_command(
                COMMAND_DRAFT_SELECTIONS,
                view_id="v-rb",
                page_id=page.page_id,
                op="add",
                bounds=bounds,
                name=name,
            )
            self.assertTrue(added.result["ok"], added.result)
        removed = fx.shell.execute_command(
            COMMAND_DRAFT_SELECTIONS,
            view_id="v-rb",
            page_id=page.page_id,
            op="remove",
            selection_id=1,
        )
        self.assertTrue(removed.result["ok"], removed.result)
        activated = fx.shell.execute_command(
            COMMAND_DRAFT_SELECTIONS,
            view_id="v-rb",
            page_id=page.page_id,
            op="activate",
            selection_id=2,
        )
        self.assertTrue(activated.result["ok"], activated.result)
        self.assertTrue(fx.activate_tool("v-rb", CROP_TOOL_ID))
        result = fx.manager.remap_page_geometry(
            [page.page_id], {}, {}, on_error_clear=True
        )
        self.assertTrue(result["ok"], result)
        self.assertTrue(result.get("cleared_on_error"))
        store = fx.manager._draft_store()
        self.assertEqual(tuple(store.entries_for_page(page.page_id)), ())
        restored = fx.shell.execute_command(
            COMMAND_RESTORE_SELECTIONS, snapshot=result["snapshot"]
        )
        self.assertTrue(restored.ok, restored.message)
        entries = list(store.entries_for_page(page.page_id))
        self.assertEqual(
            [(int(entry.selection_id), entry.name) for entry in entries],
            [(2, "B"), (3, "C")],
        )
        self.assertEqual(store.active_id(page.page_id), 2)
        self.assertEqual(store.entry(page.page_id, 2).name, "B")

    def test_page_deleted_clears_temporary_drafts(self):
        fx = _make_fixture()
        self.addCleanup(fx.close)
        page, _snap, _sample, _volume = _add_real_path_view(
            fx, "v-del", "p-del"
        )
        other_page, _snap2, _sample2, _volume2 = _add_real_path_view(
            fx, "v-del-other", "p-del-other"
        )
        for view_id, page_id in (
            ("v-del", page.page_id),
            ("v-del-other", other_page.page_id),
        ):
            added = fx.shell.execute_command(
                COMMAND_DRAFT_SELECTIONS,
                view_id=view_id,
                page_id=page_id,
                op="add",
                bounds=[1.0, 2.0, 2.0, 3.0],
            )
            self.assertTrue(added.result["ok"], added.result)
        store = fx.manager._draft_store()
        self.assertTrue(tuple(store.entries_for_page(page.page_id)))
        self.assertTrue(tuple(store.entries_for_page(other_page.page_id)))
        fx.manager.on_workspace_page_deleted({"page_id": page.page_id})
        self.assertEqual(tuple(store.entries_for_page(page.page_id)), ())
        self.assertIsNone(store.active_id(page.page_id))
        self.assertTrue(tuple(store.entries_for_page(other_page.page_id)))

if __name__ == "__main__":
    unittest.main()
