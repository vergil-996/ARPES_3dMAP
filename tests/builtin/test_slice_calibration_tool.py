# -*- coding: utf-8 -*-
"""Comprehensive tests for the 2D floating slice calibration tool."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import numpy as np
from PyQt5.QtCore import Qt
from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import QApplication, QDialogButtonBox

from bandscope.builtin.calibration.entry import COMMAND_EXPORT_SOURCE, CalibrationPlugin
from bandscope.builtin.calibration.slice_geometry import (
    AXIS_HORIZONTAL,
    AXIS_VERTICAL,
    MODE_THREE_LINE,
    MODE_THREE_POINT,
    build_slice_context,
    choose_calibration_mode,
    default_target_unit,
    is_axis_slice_snapshot,
)
from bandscope.builtin.calibration.slice_tool import (
    HANDLE_L1,
    HANDLE_L2,
    HANDLE_P1,
    HANDLE_P2,
    HANDLE_ZERO_ARROW,
    HANDLE_ZERO_LINE,
    HANDLE_ZERO_PT,
    SliceCalibrationController,
)
from bandscope.contracts.canvas import EventAction, PointerEvent2D
from bandscope.contracts.data import AxisSpec, DataKind, DataScope, DataSnapshot, ScanAxisSpec
from bandscope.contracts.ui import WorkspaceContext
from tests.integration._parity_flow_support import boot_flow_runtime
from tests.support.environment import isolate_runtime


def _make_axis(role: str, values, unit: str = "", label: str = "", flipped: bool = False) -> AxisSpec:
    arr = np.asarray(values, dtype=np.float64).reshape(-1)
    return AxisSpec(
        role=role,
        label=label or role,
        unit=unit,
        values=arr,
        is_monotonic=True,
        is_uniform=True,
        is_flipped_display=flipped,
    )


def _make_source_snapshot(
    kx=None,
    ky=None,
    e=None,
    *,
    unit_x="",
    unit_y="",
    unit_e="",
    source_id="src-a",
    generation=1,
    with_scan=False,
) -> DataSnapshot:
    kx = np.linspace(-1.0, 1.0, 11) if kx is None else np.asarray(kx, dtype=np.float64)
    ky = np.linspace(-0.5, 0.5, 9) if ky is None else np.asarray(ky, dtype=np.float64)
    e = np.linspace(-1.0, 0.0, 6) if e is None else np.asarray(e, dtype=np.float64)
    if with_scan:
        arr = np.arange(kx.size * ky.size * e.size * 3, dtype=np.float32).reshape(kx.size, ky.size, e.size, 3)
        scan = ScanAxisSpec(scan_type="time", label="Delay", unit="fs", values=np.array([0.0, 100.0, 200.0]), is_monotonic=True, frame_count=3)
        kind = DataKind.VOLUME_4D
    else:
        arr = np.arange(kx.size * ky.size * e.size, dtype=np.float32).reshape(kx.size, ky.size, e.size)
        scan = None
        kind = DataKind.VOLUME_3D
    return DataSnapshot(
        scope=DataScope.SOURCE_RAW,
        kind=kind,
        source_id=source_id,
        array=arr,
        axes=(
            _make_axis("X", kx, unit_x, "kx"),
            _make_axis("Y", ky, unit_y, "ky"),
            _make_axis("E", e, unit_e, "E"),
        ),
        data_generation=generation,
        scan=scan,
    )


def _make_map_snapshot(
    source_snap: DataSnapshot,
    h_role: str,
    v_role: str,
    *,
    plane: str,
    h_range=None,
    v_range=None,
    rotation_deg: float = 0.0,
    rotation_applied: bool = False,
    e_flipped: bool = False,
    page_id: str = "page-1",
) -> DataSnapshot:
    by_role = {ax.role: ax for ax in source_snap.axes}
    hx = by_role[h_role]
    vx = by_role[v_role]
    hr = (0, hx.values.size - 1) if h_range is None else h_range
    vr = (0, vx.values.size - 1) if v_range is None else v_range
    hv = hx.values[hr[0] : hr[1] + 1]
    vv = vx.values[vr[0] : vr[1] + 1]
    meta = {
        "plane": plane,
        "integration": "axis_sum",
        "rotation_applied": bool(rotation_applied),
        "slice_full_shape": [ax.values.size for ax in source_snap.axes],
        "slice_rotation_shape": [source_snap.axes[0].values.size, source_snap.axes[1].values.size],
        "slice_role_ranges": {h_role: list(hr), v_role: list(vr)},
    }
    return DataSnapshot(
        scope=DataScope.DISPLAYED_CURRENT,
        kind=DataKind.MAP_2D,
        source_id=source_snap.source_id,
        array=np.zeros((vv.size, hv.size), dtype=np.float32),
        axes=(
            _make_axis(h_role, hv, hx.unit, hx.label, flipped=(h_role == "E" and e_flipped)),
            _make_axis(v_role, vv, vx.unit, vx.label, flipped=(v_role == "E" and e_flipped)),
        ),
        data_generation=source_snap.data_generation,
        page_id=page_id,
        rotation_deg=rotation_deg,
        e_flipped=e_flipped,
        metadata=meta,
    )


def _pointer(phase: str, data_xy=None, *, hit_handle=None, hit_overlay=None, button="left"):
    return PointerEvent2D(
        view_id="view-1",
        page_id="page-1",
        phase=phase,
        button=button,
        modifiers=frozenset(),
        viewport_xy=(10.0, 10.0),
        data_xy=data_xy,
        in_axes=True,
        pixel_tolerance_data=(0.01, 0.01),
        hit_overlay_id=hit_overlay,
        hit_handle_id=hit_handle,
    )


class SliceGeometryAndModeTests(unittest.TestCase):
    def test_mode_selection_rules(self):
        # Same non-empty units -> three_point even on XZ
        self.assertEqual(choose_calibration_mode("xy", "Å⁻¹", "Å⁻¹"), MODE_THREE_POINT)
        self.assertEqual(choose_calibration_mode("xz", "eV", "eV"), MODE_THREE_POINT)
        # Different or single-side empty -> three_line even on XY
        self.assertEqual(choose_calibration_mode("xy", "Å⁻¹", "eV"), MODE_THREE_LINE)
        self.assertEqual(choose_calibration_mode("xy", "Å⁻¹", ""), MODE_THREE_LINE)
        self.assertEqual(choose_calibration_mode("yz", "", "eV"), MODE_THREE_LINE)
        # Both empty -> by plane
        self.assertEqual(choose_calibration_mode("xy", "", ""), MODE_THREE_POINT)
        self.assertEqual(choose_calibration_mode("xz", "", ""), MODE_THREE_LINE)
        self.assertEqual(choose_calibration_mode("yz", "", ""), MODE_THREE_LINE)

    def test_default_target_units(self):
        self.assertEqual(default_target_unit("X", ""), "Å⁻¹")
        self.assertEqual(default_target_unit("Y", ""), "Å⁻¹")
        self.assertEqual(default_target_unit("E", ""), "eV")
        self.assertEqual(default_target_unit("X", "deg"), "deg")
        self.assertEqual(default_target_unit("E", "meV"), "meV")

    def test_crop_flip_and_swapped_axes_roundtrip_to_fractional_source_indices(self):
        src = _make_source_snapshot(
            kx=np.arange(11, dtype=np.float64) * 0.2,
            ky=np.arange(9, dtype=np.float64) * 0.1,
            e=np.linspace(-2.0, 0.0, 6),
        )
        # Cropped XY with swapped display axes (Y horizontal, X vertical)
        view_swapped = _make_map_snapshot(
            src, "Y", "X", plane="xy", h_range=(2, 7), v_range=(3, 9)
        )
        ctx = build_slice_context(view_swapped, src, view_id="v1", page_id="p1", page_kind="builtin:axis_integral")
        dx, dy = ctx.source_index_to_display_data(2.5, 6.5)
        ih, iv = ctx.display_data_to_source_index(dx, dy)
        self.assertAlmostEqual(ih, 2.5, places=9)
        self.assertAlmostEqual(iv, 6.5, places=9)
        gap, _ = ctx.measure_axis_lines(AXIS_HORIZONTAL, 2.5, 6.5)
        self.assertAlmostEqual(gap, 4.0, places=9)

    def test_rotation_30_deg_xy_exact_xz_yz_disable_only_momentum_axis(self):
        src = _make_source_snapshot()
        # XY rotated 30°: both axes enabled, roundtrip exact
        xy = _make_map_snapshot(src, "X", "Y", plane="xy", rotation_deg=30.0, rotation_applied=True)
        xy_ctx = build_slice_context(xy, src, page_kind="builtin:axis_integral")
        self.assertTrue(xy_ctx.h_enabled)
        self.assertTrue(xy_ctx.v_enabled)
        self.assertTrue(xy_ctx.can_three_point)
        dx, dy = xy_ctx.source_index_to_display_data(3.5, 5.25)
        ih, iv = xy_ctx.display_data_to_source_index(dx, dy)
        self.assertAlmostEqual(ih, 3.5, places=9)
        self.assertAlmostEqual(iv, 5.25, places=9)

        # XZ rotated 30°: horizontal X disabled, vertical E still enabled
        xz = _make_map_snapshot(src, "X", "E", plane="xz", rotation_deg=30.0, rotation_applied=True)
        xz_ctx = build_slice_context(xz, src, page_kind="builtin:axis_integral")
        self.assertFalse(xz_ctx.h_enabled)
        self.assertTrue(xz_ctx.v_enabled)
        self.assertIn("旋转", xz_ctx.h_disabled_reason)

        # Reset rotation to 0° -> X re-enabled
        xz_reset = _make_map_snapshot(src, "X", "E", plane="xz", rotation_deg=0.0, rotation_applied=False)
        xz_reset_ctx = build_slice_context(xz_reset, src, page_kind="builtin:axis_integral")
        self.assertTrue(xz_reset_ctx.h_enabled)
        self.assertTrue(xz_reset_ctx.v_enabled)

    def test_path_slice_snapshot_is_excluded(self):
        src = _make_source_snapshot()
        snap = _make_map_snapshot(src, "X", "E", plane="xz")
        self.assertFalse(is_axis_slice_snapshot(snap, page_kind="builtin:path_slice"))


class _FakeOverlayLayer:
    def __init__(self):
        self.saved = []
        self.released = False

    def set_items(self, items):
        self.saved = list(items)

    def clear(self):
        self.saved.clear()

    def release(self):
        self.released = True


class _FakeRuntime:
    def __init__(self, source_snap: DataSnapshot, view_snap: DataSnapshot, page_kind: str = "builtin:axis_integral"):
        self.source_snap = source_snap
        self.view_snap = view_snap
        self.page_kind = page_kind
        self.layer = _FakeOverlayLayer()
        self.calls = []
        self.notices = []
        self._fail_next = None
        self._workspace = SimpleNamespace(
            active_view=lambda: SimpleNamespace(view_id="view-1", page_id="page-1"),
            get_page=lambda pid: SimpleNamespace(page_id=pid, page_kind=self.page_kind, source_id=self.source_snap.source_id),
        )
        self._canvas = SimpleNamespace(
            capture_view_snapshot=lambda vid: self.view_snap,
            acquire_overlay_layer=lambda vid, lid, z_order=85: self.layer,
            activate_tool=lambda vid, tid: True,
            deactivate_tool=lambda vid, reason="": None,
        )

    def _source_snapshot(self, **_kwargs):
        return self.source_snap

    def _main_window_parent(self, explicit=None):
        return explicit

    def _notify(self, level, msg):
        self.notices.append((level, msg))

    def apply_axes_in_place(self, **kwargs):
        self.calls.append(dict(kwargs))
        if self._fail_next is not None:
            return dict(self._fail_next)
        # Update source_snap & view_snap with committed axes
        axes = list(self.source_snap.axes)
        units = kwargs.get("units") or {}
        by_role = {"X": 0, "Y": 1, "E": 2}
        for role, key in (("X", "x"), ("Y", "y"), ("E", "e")):
            if kwargs.get(key) is not None:
                idx = by_role[role]
                old = axes[idx]
                u = units.get(role)
                axes[idx] = _make_axis(role, kwargs[key], old.unit if u is None else str(u), old.label)
        self.source_snap = DataSnapshot(
            scope=DataScope.SOURCE_RAW,
            kind=self.source_snap.kind,
            source_id=self.source_snap.source_id,
            array=self.source_snap.array,
            axes=tuple(axes),
            data_generation=self.source_snap.data_generation + 1,
            scan=self.source_snap.scan,
        )
        self.view_snap = _make_map_snapshot(
            self.source_snap,
            self.view_snap.axes[0].role,
            self.view_snap.axes[1].role,
            plane=self.view_snap.metadata["plane"],
            h_range=tuple(self.view_snap.metadata["slice_role_ranges"][self.view_snap.axes[0].role]),
            v_range=tuple(self.view_snap.metadata["slice_role_ranges"][self.view_snap.axes[1].role]),
            rotation_deg=self.view_snap.rotation_deg,
            rotation_applied=self.view_snap.metadata.get("rotation_applied", False),
        )
        return {"ok": True, "code": "ok", "source_id": self.source_snap.source_id}


class SliceCalibrationInteractionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_spacing_drag_manual_override_and_reset_semantics(self):
        # X: 0.0 .. 1.0 (11 pts, step 0.1), E: 0.0 .. 0.5 (6 pts, step 0.1)
        src = _make_source_snapshot(
            kx=np.linspace(0.0, 1.0, 11),
            e=np.linspace(0.0, 0.5, 6),
            unit_x="Å⁻¹",
            unit_e="eV",
        )
        view = _make_map_snapshot(src, "X", "E", plane="xz")
        rt = _FakeRuntime(src, view)
        ctrl = SliceCalibrationController(rt)
        try:
            ctrl.on_tool_activated("view-1")
            self.assertEqual(ctrl.session.mode, MODE_THREE_LINE)
            self.assertEqual(ctrl.session.active_axis, AXIS_VERTICAL)
            draft = ctrl.session.current_line_draft()
            # Move L1 -> 0.0 (idx 0), L2 -> 0.4 (idx 4) => measured = 0.40
            ctrl.handle_pointer_event(_pointer("press", (0.5, 0.0), hit_handle=HANDLE_L1))
            ctrl.handle_pointer_event(_pointer("move", (0.5, 0.0)))
            self.assertTrue(ctrl.bubble.isVisible())
            ctrl.handle_pointer_event(_pointer("release", (0.5, 0.0)))
            self.assertFalse(ctrl.bubble.isVisible())
            ctrl.handle_pointer_event(_pointer("press", (0.5, 0.4), hit_handle=HANDLE_L2))
            ctrl.handle_pointer_event(_pointer("release", (0.5, 0.4)))
            self.assertAlmostEqual(float(draft.distance_text), 0.4, places=6)

            # Manual edit to 0.50 then reset -> restores 0.40 and hides popup
            ctrl._on_distance_edited("0.50")
            ctrl.reset_spacing()
            self.assertAlmostEqual(float(draft.distance_text), 0.4, places=6)
            self.assertFalse(ctrl.spacing_popup.isVisible())

            # Drag L2 to 0.45 -> immediately replaces unconfirmed manual input
            ctrl._on_distance_edited("0.50")
            ctrl.handle_pointer_event(_pointer("press", (0.5, 0.4), hit_handle=HANDLE_L2))
            self.assertTrue(ctrl.spacing_popup.isVisible())
            ctrl.handle_pointer_event(_pointer("move", (0.5, 0.45)))
            self.assertTrue(ctrl.bubble.isVisible())
            ctrl.handle_pointer_event(_pointer("release", (0.5, 0.45)))
            self.assertAlmostEqual(float(draft.distance_text), 0.45, places=6)

            # Edit to 0.90 then reset -> restores 0.45
            ctrl._on_distance_edited("0.90")
            ctrl.reset_spacing()
            self.assertAlmostEqual(float(draft.distance_text), 0.45, places=6)
        finally:
            ctrl.dispose()

    def test_axis_toggle_preserves_drafts_and_mode_stays_locked_after_unit_change(self):
        # XY with unit_x="Å⁻¹", unit_y="" -> starts in three_line mode
        src = _make_source_snapshot(unit_x="Å⁻¹", unit_y="")
        view = _make_map_snapshot(src, "X", "Y", plane="xy")
        rt = _FakeRuntime(src, view)
        ctrl = SliceCalibrationController(rt)
        try:
            ctrl.on_tool_activated("view-1")
            self.assertEqual(ctrl.session.mode, MODE_THREE_LINE)
            self.assertEqual(ctrl.session.active_axis, AXIS_VERTICAL)
            ctrl._on_distance_edited("1.23")
            ctrl._on_unit_edited("Å⁻¹")
            # Switch to horizontal, edit, switch back to vertical
            self.assertTrue(ctrl.toggle_axis())
            self.assertEqual(ctrl.session.active_axis, AXIS_HORIZONTAL)
            ctrl._on_distance_edited("2.34")
            self.assertTrue(ctrl.toggle_axis())
            self.assertEqual(ctrl.session.active_axis, AXIS_VERTICAL)
            self.assertEqual(ctrl.session.current_line_draft().distance_text, "1.23")
            self.assertEqual(ctrl.session.current_line_draft().unit_text, "Å⁻¹")

            # Confirm vertical axis with unit "Å⁻¹" so both axes now have "Å⁻¹"
            outcome = ctrl.confirm_spacing()
            self.assertTrue(outcome["ok"], outcome)
            # Mode MUST stay locked to three_line during this session!
            self.assertEqual(ctrl.session.mode, MODE_THREE_LINE)
            # Horizontal unconfirmed draft stays intact
            self.assertEqual(ctrl.session.axis_drafts[AXIS_HORIZONTAL].distance_text, "2.34")

            # Exit and re-enter -> now both units match -> three_point mode!
            ctrl.on_tool_deactivated("view-1", reason="toolbar_toggle")
            self.assertIsNone(ctrl.session)
            ctrl.on_tool_activated("view-1")
            self.assertEqual(ctrl.session.mode, MODE_THREE_POINT)
        finally:
            ctrl.dispose()

    def test_offscreen_zero_arrow_preview_and_reset(self):
        # E slice displays [-1.0, -0.2], confirmed zero at 0.0 (off-screen!)
        src = _make_source_snapshot(e=np.linspace(-1.0, 0.2, 7), unit_x="Å⁻¹", unit_e="eV")
        view = _make_map_snapshot(src, "X", "E", plane="xz", v_range=(0, 4))  # -1.0 .. -0.2
        rt = _FakeRuntime(src, view)
        ctrl = SliceCalibrationController(rt)
        try:
            ctrl.on_tool_activated("view-1")
            handles = [getattr(i, "hit_id", None) for i in rt.layer.saved]
            self.assertIn(HANDLE_ZERO_ARROW, handles)
            # Drag arrow into view at -0.4
            ctrl.handle_pointer_event(_pointer("press", (0.0, -0.2), hit_handle=HANDLE_ZERO_ARROW))
            ctrl.handle_pointer_event(_pointer("move", (0.0, -0.4)))
            ctrl.handle_pointer_event(_pointer("release", (0.0, -0.4)))
            handles_after = [getattr(i, "hit_id", None) for i in rt.layer.saved]
            self.assertIn(HANDLE_ZERO_LINE, handles_after)
            # Reset zero -> restores off-screen arrow!
            ctrl.reset_zero()
            handles_reset = [getattr(i, "hit_id", None) for i in rt.layer.saved]
            self.assertIn(HANDLE_ZERO_ARROW, handles_reset)
        finally:
            ctrl.dispose()

    def test_three_point_confirm_spacing_and_stale_generation_rejection(self):
        src = _make_source_snapshot(
            kx=np.linspace(-1.0, 1.0, 9),
            ky=np.linspace(-1.0, 1.0, 9),
            unit_x="Å⁻¹",
            unit_y="Å⁻¹",
        )
        view = _make_map_snapshot(src, "X", "Y", plane="xy")
        rt = _FakeRuntime(src, view)
        ctrl = SliceCalibrationController(rt)
        try:
            ctrl.on_tool_activated("view-1")
            self.assertEqual(ctrl.session.mode, MODE_THREE_POINT)
            rt._fail_next = {"ok": False, "code": "invalid_params", "message": "数据源已变化，请重新打开定标。"}
            failed = ctrl.confirm_spacing()
            self.assertFalse(failed["ok"])
            self.assertTrue(ctrl.spacing_popup.isVisible())
            self.assertIn("数据源已变化", ctrl.spacing_popup.error_label.text())
        finally:
            ctrl.dispose()


class CardExportAndAxisDialogIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_source_switch_a_b_a_exports_fresh_full_volume_for_card_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            a_path = root / "source_a.npz"
            b_path = root / "source_b.npz"
            arr_a = np.arange(3 * 4 * 5 * 2, dtype=np.float32).reshape(3, 4, 5, 2)
            arr_b = np.full((2, 3, 4), 9.0, dtype=np.float32)
            np.savez(
                a_path,
                sample=arr_a,
                kx=np.array([-1.0, 0.0, 1.0]),
                ky=np.array([-1.5, -0.5, 0.5, 1.5]),
                E=np.array([-0.4, -0.3, -0.2, -0.1, 0.0]),
                time=np.array([0.0, 50.0]),
                kx_unit=np.array(["Å⁻¹"]),
                ky_unit=np.array(["Å⁻¹"]),
                E_unit=np.array(["eV"]),
                scan_type=np.array(["time"]),
                scan_name=np.array(["Delay"]),
                scan_unit=np.array(["fs"]),
            )
            np.savez(
                b_path,
                sample=arr_b,
                kx=np.array([0.0, 1.0]),
                ky=np.array([0.0, 1.0, 2.0]),
                E=np.array([0.0, 1.0, 2.0, 3.0]),
            )
            runtime, _boot = boot_flow_runtime(root)
            try:
                shell = runtime.services.lookup("core.shell")
                workspace = runtime.services.lookup("core.workspace")
                data = runtime.services.lookup("core.data")
                res_a = shell.execute_command("builtin.data.load_source", path=str(a_path), auto_open=False)
                res_b = shell.execute_command("builtin.data.load_source", path=str(b_path), auto_open=False)
                sid_a = res_a.result.source_id
                sid_b = res_b.result.source_id
                # Create home pages so capture_view_data(page_id=...) can target each source.
                workspace.create_page("builtin:home", source_id=sid_a, params={"frame_index": 0}, title="A", open_view=False, activate=False)
                workspace.create_page("builtin:home", source_id=sid_b, title="B", open_view=False, activate=False)
                # Confirm stale generation check rejects write without mutating A.
                stale_res = shell.execute_command(
                    "builtin.data.apply_calibration",
                    source_id=sid_a,
                    kind="slice_spacing",
                    e=[0.0, 1.0, 2.0, 3.0, 4.0],
                    units={"E": "eV"},
                    expected_data_generation=999999,
                )
                self.assertFalse(stale_res.result.ok)
                np.testing.assert_allclose(
                    [ax for ax in data.list_axes(sid_a) if ax.role == "E"][0].values,
                    [-0.4, -0.3, -0.2, -0.1, 0.0],
                )
                # Calibrate B so last_snapshot points at B!
                workspace.switch_source(sid_b)
                cal_plugin = runtime.active_instance("builtin.calibration").plugin.runtime
                cal_plugin.apply_axes_in_place(
                    source_id=sid_b,
                    kind="slice_spacing",
                    e=np.array([0.0, 2.0, 4.0, 6.0]),
                    units={"E": "eV"},
                )
                # Export A explicitly via card command (4D NPZ + MAT)
                out_npz = root / "a_out.npz"
                out_mat = root / "a_out.mat"
                r1 = shell.execute_command(COMMAND_EXPORT_SOURCE, source_id=sid_a, path=str(out_npz))
                r2 = shell.execute_command(COMMAND_EXPORT_SOURCE, source_id=sid_a, path=str(out_mat))
                self.assertTrue(r1.ok and r1.result["ok"], r1)
                self.assertTrue(r2.ok and r2.result["ok"], r2)
                with np.load(out_npz) as loaded:
                    np.testing.assert_allclose(loaded["sample"], arr_a)
                    np.testing.assert_allclose(loaded["E"], [-0.4, -0.3, -0.2, -0.1, 0.0])
                    np.testing.assert_allclose(loaded["time"], [0.0, 50.0])
                    self.assertEqual(str(loaded["scan_unit"][0]), "fs")
                from scipy.io import loadmat

                mat = loadmat(str(out_mat))
                np.testing.assert_allclose(mat["sample"], arr_a)
                np.testing.assert_allclose(mat["E"].ravel(), [-0.4, -0.3, -0.2, -0.1, 0.0])
                # Also verify 3D source B NPZ + MAT roundtrip keeps calibrated coordinates!
                b_npz = root / "b_out.npz"
                b_mat = root / "b_out.mat"
                rb1 = shell.execute_command(COMMAND_EXPORT_SOURCE, source_id=sid_b, path=str(b_npz))
                rb2 = shell.execute_command(COMMAND_EXPORT_SOURCE, source_id=sid_b, path=str(b_mat))
                self.assertTrue(rb1.ok and rb1.result["ok"], rb1)
                self.assertTrue(rb2.ok and rb2.result["ok"], rb2)
                with np.load(b_npz) as loaded_b:
                    np.testing.assert_allclose(loaded_b["sample"], arr_b)
                    np.testing.assert_allclose(loaded_b["E"], [0.0, 2.0, 4.0, 6.0])
                mat_b = loadmat(str(b_mat))
                np.testing.assert_allclose(mat_b["sample"], arr_b)
                np.testing.assert_allclose(mat_b["E"].ravel(), [0.0, 2.0, 4.0, 6.0])
                # Cancel save creates no file
                cancel_path = root / "should_not_exist.npz"
                from unittest import mock

                with mock.patch("PyQt5.QtWidgets.QFileDialog.getSaveFileName", return_value=("", "")):
                    rc = shell.execute_command(COMMAND_EXPORT_SOURCE, source_id=sid_a)
                self.assertEqual(rc.result["code"], "cancelled")
                self.assertFalse(cancel_path.exists())
            finally:
                runtime.shutdown()

    def test_axis_assignment_dialog_uses_icon_buttons_without_old_calibration_entries(self):
        from bandscope.builtin.data.axis_assignment_dialog import AxisAssignmentDialog
        from bandscope.core.axis_assignment import AxisAssignment

        assignment = AxisAssignment(
            array_key="sample",
            original_shape=(3, 4, 5),
            role_order=["X", "Y", "E"],
            axis_roles={"X": 0, "Y": 1, "E": 2},
            coord_keys={"X": "kx", "Y": "ky", "E": "E"},
            coord_units={"X": "Å⁻¹", "Y": "Å⁻¹", "E": "eV"},
        )
        candidates = {
            "kx": np.arange(3, dtype=np.float64),
            "ky": np.arange(4, dtype=np.float64),
            "E": np.arange(5, dtype=np.float64),
        }
        dlg = AxisAssignmentDialog(assignment, assignment, candidates, as_new_source=True)
        try:
            self.assertFalse(hasattr(dlg, "calibration_button"))
            self.assertFalse(hasattr(dlg, "energy_calibration_button"))
            self.assertFalse(hasattr(dlg, "calibration_requested"))
            self.assertFalse(hasattr(dlg, "energy_calibration_requested"))
            ok_btn = dlg.button_box.button(QDialogButtonBox.Ok)
            cancel_btn = dlg.button_box.button(QDialogButtonBox.Cancel)
            for btn, expected_name in (
                (dlg.restore_button, "恢复自动分配"),
                (dlg.drawing_ratio_button, "绘制比例设置"),
                (ok_btn, "作为新数据源打开"),
                (cancel_btn, "取消"),
            ):
                self.assertEqual(btn.text(), "")
                self.assertFalse(btn.icon().isNull())
                self.assertEqual(btn.accessibleName(), expected_name)
        finally:
            dlg.deleteLater()

    def test_source_card_export_button_emits_only_export(self):
        from bandscope.builtin.workspace.page_tree import PageTreePanel

        panel = PageTreePanel()
        try:
            panel.set_source_summary("A", "a.npz", (3, 4, 5), "CPU", source_id="src-a")
            events = []
            panel.source_assignment_requested.connect(lambda: events.append("assign"))
            panel.source_export_requested.connect(lambda sid: events.append(("export", sid)))
            panel.source_export_button.click()
            self.assertEqual(events, [("export", "src-a")])
            events.clear()
            panel.source_export_button.setFocus()
            QTest.keyClick(panel.source_export_button, Qt.Key_Space)
            self.assertEqual(events, [("export", "src-a")])
        finally:
            panel.deleteLater()

    def test_vector_tool_buttons_recolor_between_dark_and_light_themes(self):
        from PyQt5.QtCore import QSize
        from bandscope.builtin.calibration.slice_popups import SliceSpacingPopup, SliceZeroPopup
        from bandscope.builtin.calibration.slice_tool import create_slice_calibration_button
        from bandscope.builtin.workspace.page_tree import PageTreePanel
        from bandscope.ui import theme

        def _avg_luma(icon) -> float:
            img = icon.pixmap(QSize(24, 24)).toImage()
            total = 0.0
            count = 0
            for y in range(img.height()):
                for x in range(img.width()):
                    c = img.pixelColor(x, y)
                    if c.alpha() > 40:
                        total += 0.299 * c.red() + 0.587 * c.green() + 0.114 * c.blue()
                        count += 1
            return total / count if count else -1.0

        original = theme.current_theme()
        sp = SliceSpacingPopup()
        zp = SliceZeroPopup()
        panel = PageTreePanel()
        toolbar_btn = create_slice_calibration_button(panel, None)
        try:
            theme.set_theme("dark")
            dark_lumas = {
                "toolbar": _avg_luma(toolbar_btn.icon()),
                "spacing_confirm": _avg_luma(sp.confirm_button.icon()),
                "spacing_reset": _avg_luma(sp.reset_button.icon()),
                "zero_confirm": _avg_luma(zp.confirm_button.icon()),
                "zero_reset": _avg_luma(zp.reset_button.icon()),
                "card_export": _avg_luma(panel.source_export_button.icon()),
            }

            theme.set_theme("light")
            light_lumas = {
                "toolbar": _avg_luma(toolbar_btn.icon()),
                "spacing_confirm": _avg_luma(sp.confirm_button.icon()),
                "spacing_reset": _avg_luma(sp.reset_button.icon()),
                "zero_confirm": _avg_luma(zp.confirm_button.icon()),
                "zero_reset": _avg_luma(zp.reset_button.icon()),
                "card_export": _avg_luma(panel.source_export_button.icon()),
            }
            for key in dark_lumas:
                self.assertGreater(
                    dark_lumas[key],
                    light_lumas[key] + 40.0,
                    f"{key} icon should be bright in dark theme and dark in light theme "
                    f"(dark={dark_lumas[key]:.1f}, light={light_lumas[key]:.1f})",
                )
        finally:
            theme.set_theme(original)
            sp.cleanup()
            zp.cleanup()
            panel.deleteLater()


if __name__ == "__main__":
    unittest.main()
