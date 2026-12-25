# -*- coding: utf-8 -*-
"""路径切片结果页的悬浮定标：只定能量纵轴并写回来源数据体（合成数据）。"""
from __future__ import annotations

import os
import sys
import unittest
from dataclasses import replace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("MPLBACKEND", "Agg")

import numpy as np
from PyQt5.QtWidgets import QApplication

from bandscope.builtin.calibration.entry import _slot_contributions
from bandscope.builtin.calibration.slice_geometry import (
    AXIS_HORIZONTAL,
    AXIS_VERTICAL,
    MODE_THREE_LINE,
    PATH_AXIS_DISABLED_REASON,
    PATH_SLICE_PAGE_KIND,
    build_path_slice_context,
    is_axis_slice_snapshot,
    is_path_slice_snapshot,
)
from bandscope.builtin.calibration.slice_tool import (
    HANDLE_L1,
    HANDLE_L2,
    HANDLE_ZERO_ARROW,
    SliceCalibrationController,
)
from bandscope.contracts.data import DataKind, DataScope, DataSnapshot
from bandscope.contracts.ui import WorkspaceContext
from tests.builtin.test_slice_calibration_tool import (
    _FakeRuntime,
    _make_axis,
    _make_map_snapshot,
    _make_source_snapshot,
    _pointer,
)


def _make_path_snapshot(
    source_snap: DataSnapshot,
    *,
    k_values,
    e_range,
    page_id: str = "page-1",
    e_flipped: bool = False,
) -> DataSnapshot:
    """路径切片结果页快照：横轴 K（路径 k）、纵轴 E（来源 E 的连续子区间）。"""
    e_axis = source_snap.axes[2]
    lo, hi = (int(v) for v in e_range)
    k = np.asarray(k_values, dtype=np.float64).reshape(-1)
    e_values = np.asarray(e_axis.values[lo:hi + 1], dtype=np.float64)
    return DataSnapshot(
        scope=DataScope.DISPLAYED_CURRENT,
        kind=DataKind.MAP_2D,
        source_id=source_snap.source_id,
        array=np.zeros((e_values.size, k.size), dtype=np.float32),
        axes=(
            _make_axis("K", k, "1/A", "k"),
            _make_axis("E", e_values, e_axis.unit, e_axis.label, flipped=e_flipped),
        ),
        data_generation=source_snap.data_generation,
        page_id=page_id,
        # 来源旋转已体现在路径 k 上；路径页上下文必须忽略它。
        rotation_deg=12.0,
        e_flipped=e_flipped,
        metadata={
            "path_k_full": [float(v) for v in k],
            "path_e_full": [float(v) for v in np.asarray(e_axis.values, dtype=np.float64)],
            "path_k_trim": [0, int(k.size) - 1],
            "path_e_trim": [lo, hi],
            "path_calibrated": True,
        },
    )


class _PathFakeRuntime(_FakeRuntime):
    """路径页的假运行时：提交后按同一段序号重建路径视图快照。"""

    def apply_axes_in_place(self, **kwargs):
        self.calls.append(dict(kwargs))
        if self._fail_next is not None:
            return dict(self._fail_next)
        axes = list(self.source_snap.axes)
        units = kwargs.get("units") or {}
        if kwargs.get("e") is not None:
            old = axes[2]
            unit = units.get("E")
            axes[2] = _make_axis("E", kwargs["e"], old.unit if unit is None else str(unit), old.label)
        self.source_snap = replace(
            self.source_snap,
            axes=tuple(axes),
            data_generation=self.source_snap.data_generation + 1,
        )
        meta = self.view_snap.metadata
        self.view_snap = _make_path_snapshot(
            self.source_snap,
            k_values=np.asarray(meta["path_k_full"], dtype=np.float64),
            e_range=tuple(int(v) for v in meta["path_e_trim"]),
            page_id=str(self.view_snap.page_id or ""),
            e_flipped=bool(self.view_snap.e_flipped),
        )
        return {"ok": True, "code": "ok", "source_id": self.source_snap.source_id}


class PathSliceCalibrationGeometryTests(unittest.TestCase):
    def _pair(self, *, e=None, e_range=(1, 4), e_flipped=False):
        src = _make_source_snapshot(
            kx=np.arange(11, dtype=np.float64) * 0.2,
            ky=np.arange(9, dtype=np.float64) * 0.1,
            e=np.linspace(-2.0, 0.0, 8) if e is None else e,
            unit_e="eV",
        )
        view = _make_path_snapshot(
            src,
            k_values=np.arange(7, dtype=np.float64) * 0.5,
            e_range=e_range,
            e_flipped=e_flipped,
        )
        return src, view

    def test_snapshot_detection(self):
        src, view = self._pair()
        self.assertTrue(is_path_slice_snapshot(view))
        self.assertTrue(is_path_slice_snapshot(view, page_kind=PATH_SLICE_PAGE_KIND))
        self.assertFalse(is_path_slice_snapshot(view, page_kind="builtin:axis_integral"))
        self.assertFalse(is_axis_slice_snapshot(view, page_kind=PATH_SLICE_PAGE_KIND))
        axis_view = _make_map_snapshot(src, "X", "E", plane="xz")
        self.assertFalse(is_path_slice_snapshot(axis_view))
        self.assertFalse(is_path_slice_snapshot(replace(view, metadata={})))
        self.assertFalse(is_path_slice_snapshot(None))

    def test_context_disables_path_axis_and_maps_energy_to_source(self):
        src, view = self._pair(e_range=(1, 4))
        ctx = build_path_slice_context(view, src, view_id="v1", page_id="p1")
        self.assertEqual(ctx.plane, "path")
        self.assertEqual(ctx.h_role, "K")
        self.assertEqual(ctx.v_role, "E")
        self.assertFalse(ctx.h_enabled)
        self.assertTrue(ctx.v_enabled)
        self.assertFalse(ctx.can_three_point)
        self.assertEqual(ctx.h_disabled_reason, PATH_AXIS_DISABLED_REASON)
        self.assertEqual(ctx.v_disabled_reason, "")
        self.assertEqual(ctx.v_range, (1, 4))
        np.testing.assert_allclose(ctx.v_values, src.axes[2].values)
        np.testing.assert_allclose(ctx.v_view_values, src.axes[2].values[1:5])
        np.testing.assert_allclose(ctx.h_values, view.axes[0].values)
        self.assertEqual(ctx.rotation_deg, 0.0)
        self.assertFalse(ctx.rotation_applied)
        self.assertEqual(ctx.data_generation, src.data_generation)
        self.assertEqual(ctx.source_id, src.source_id)
        self.assertEqual(ctx.page_id, "p1")
        self.assertEqual(ctx.view_id, "v1")
        for idx_v in (1.0, 2.5, 4.0):
            dx, dy = ctx.source_index_to_display_data(2.0, idx_v)
            ih, iv = ctx.display_data_to_source_index(dx, dy)
            self.assertAlmostEqual(ih, 2.0, places=9)
            self.assertAlmostEqual(iv, idx_v, places=9)

    def test_descending_and_flipped_energy(self):
        src, view = self._pair(e=np.linspace(0.0, -2.0, 8), e_range=(2, 6), e_flipped=True)
        ctx = build_path_slice_context(view, src)
        self.assertTrue(ctx.e_flipped)
        self.assertEqual(ctx.v_range, (2, 6))
        dx, dy = ctx.source_index_to_display_data(1.0, 5.5)
        _ih, iv = ctx.display_data_to_source_index(dx, dy)
        self.assertAlmostEqual(iv, 5.5, places=9)

    def test_rejects_non_path_snapshot(self):
        src, _view = self._pair()
        axis_view = _make_map_snapshot(src, "X", "E", plane="xz")
        with self.assertRaises(ValueError):
            build_path_slice_context(axis_view, src)


class PathSliceCalibrationControllerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication(sys.argv[:1])

    def _controller(self):
        src = _make_source_snapshot(
            kx=np.linspace(0.0, 1.0, 11),
            ky=np.linspace(0.0, 1.0, 9),
            e=np.linspace(-2.0, 0.0, 8),
            unit_x="Å⁻¹",
            unit_y="Å⁻¹",
            unit_e="eV",
        )
        view = _make_path_snapshot(src, k_values=np.linspace(0.0, 3.0, 7), e_range=(1, 4))
        rt = _PathFakeRuntime(src, view, page_kind=PATH_SLICE_PAGE_KIND)
        ctrl = SliceCalibrationController(rt)
        self.addCleanup(ctrl.dispose)
        return src, view, rt, ctrl

    def test_tool_activates_in_three_line_on_vertical_and_axis_toggle_is_blocked(self):
        _src, _view, rt, ctrl = self._controller()
        self.assertTrue(ctrl.can_activate_on_focused_view())
        ctrl.on_tool_activated("view-1")
        self.assertIsNotNone(ctrl.session)
        self.assertEqual(ctrl.session.mode, MODE_THREE_LINE)
        self.assertEqual(ctrl.session.active_axis, AXIS_VERTICAL)
        self.assertFalse(ctrl.toggle_axis())
        self.assertEqual(ctrl.session.active_axis, AXIS_VERTICAL)
        self.assertTrue(any(PATH_AXIS_DISABLED_REASON in msg for _level, msg in rt.notices))

    def test_spacing_and_zero_are_written_back_to_source_energy(self):
        src, _view, rt, ctrl = self._controller()
        ctrl.on_tool_activated("view-1")
        e_full = np.asarray(src.axes[2].values, dtype=np.float64)
        # 两条参考线拖到来源 E 的第 1、4 个采样（显示窗内），相隔 3 个采样间隔。
        for handle, index in ((HANDLE_L1, 1), (HANDLE_L2, 4)):
            ctrl.handle_pointer_event(_pointer("press", (1.0, float(e_full[index])), hit_handle=handle))
            ctrl.handle_pointer_event(_pointer("release", (1.0, float(e_full[index]))))
        draft = ctrl.session.current_line_draft()
        self.assertAlmostEqual(float(draft.distance_text), float(e_full[4] - e_full[1]), places=6)
        ctrl._on_distance_edited("1.5")
        outcome = ctrl.confirm_spacing()
        self.assertTrue(outcome["ok"], outcome)
        self.assertEqual(len(rt.calls), 1)
        call = rt.calls[0]
        self.assertEqual(call["kind"], "slice_spacing")
        self.assertEqual(call["source_id"], src.source_id)
        self.assertEqual(call["page_id"], "page-1")
        self.assertEqual(call["expected_data_generation"], 1)
        self.assertIsNone(call["x"])
        self.assertIsNone(call["y"])
        new_e = np.asarray(call["e"], dtype=np.float64)
        self.assertEqual(new_e.size, e_full.size)
        np.testing.assert_allclose(np.diff(new_e), np.full(e_full.size - 1, 0.5))
        # 已确认零点在来源 E 的最后一个采样（0 eV），间距定标不跳零点。
        self.assertAlmostEqual(float(new_e[-1]), 0.0, places=9)
        self.assertEqual((call["units"] or {}).get("E"), "eV")
        # 确认后仍是三线模式、仍定纵轴。
        self.assertEqual(ctrl.session.mode, MODE_THREE_LINE)
        self.assertEqual(ctrl.session.active_axis, AXIS_VERTICAL)

        # 零点：图外箭头拖进显示窗（来源第 2 个采样，按间距定标后的当前刻度），确认后该处为 0。
        e_now = np.asarray(rt.source_snap.axes[2].values, dtype=np.float64)
        ctrl.handle_pointer_event(_pointer("press", (1.0, float(e_now[2])), hit_handle=HANDLE_ZERO_ARROW))
        ctrl.handle_pointer_event(_pointer("release", (1.0, float(e_now[2]))))
        zero_outcome = ctrl.confirm_zero()
        self.assertTrue(zero_outcome["ok"], zero_outcome)
        self.assertEqual(len(rt.calls), 2)
        zero_call = rt.calls[1]
        self.assertEqual(zero_call["kind"], "slice_zero")
        shifted = np.asarray(zero_call["e"], dtype=np.float64)
        self.assertEqual(shifted.size, e_full.size)
        self.assertAlmostEqual(float(shifted[2]), 0.0, places=9)
        np.testing.assert_allclose(np.diff(shifted), np.full(e_full.size - 1, 0.5))

    def test_stale_generation_failure_keeps_session_and_shows_error(self):
        _src, _view, rt, ctrl = self._controller()
        ctrl.on_tool_activated("view-1")
        rt._fail_next = {"ok": False, "code": "invalid_params", "message": "数据源已变化，请重新打开定标。"}
        failed = ctrl.confirm_spacing()
        self.assertFalse(failed["ok"])
        self.assertIsNotNone(ctrl.session)
        self.assertIn("数据源已变化", ctrl.spacing_popup.error_label.text())


class PathSliceCalibrationSlotTests(unittest.TestCase):
    def test_slot_visibility(self):
        item = _slot_contributions()[0]
        self.assertTrue(
            item.when.matches(
                WorkspaceContext(view_kind="2d", page_kind=PATH_SLICE_PAGE_KIND, has_source=True)
            )
        )
        self.assertFalse(
            item.when.matches(
                WorkspaceContext(view_kind="2d", page_kind=PATH_SLICE_PAGE_KIND, has_source=False)
            )
        )
        self.assertTrue(
            item.when.matches(
                WorkspaceContext(view_kind="2d", page_kind="builtin:axis_integral", has_source=True)
            )
        )
        self.assertFalse(
            item.when.matches(
                WorkspaceContext(view_kind="2d", page_kind="builtin:home", has_source=True)
            )
        )


if __name__ == "__main__":
    unittest.main()
