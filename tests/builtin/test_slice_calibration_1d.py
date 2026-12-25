# -*- coding: utf-8 -*-
"""横轴为 E 的 1D 曲线结果页三线定标（定标工具侧，合成数据与假曲线页服务）。"""
from __future__ import annotations

import copy
import os
import sys
import unittest
from dataclasses import replace
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("MPLBACKEND", "Agg")

import numpy as np
from PyQt5.QtWidgets import QApplication

from bandscope.builtin.calibration.entry import _slot_contributions
from bandscope.builtin.calibration.slice_geometry import (
    AXIS_HORIZONTAL,
    AXIS_VERTICAL,
    CURVE_PAGE_ONLY_NOTICE,
    CURVE_PAGE_ROLLBACK_FAILED_NOTICE,
    CURVE_V_AXIS_DISABLED_REASON,
    MODE_THREE_LINE,
    SliceCalibrationContext,
    build_curve_context,
    curve_page_from_service,
    curve_page_from_snapshot,
    curve_snapshot_axis_key,
    is_curve_1d_snapshot,
    match_curve_axis_interval,
    page_axis_key_from_params,
)
from bandscope.builtin.calibration.slice_tool import (
    HANDLE_L1,
    HANDLE_L2,
    HANDLE_ZERO_ARROW,
    HANDLE_ZERO_LINE,
    LINE_REF_1,
    LINE_REF_2,
    LINE_ZERO,
    SliceCalibrationController,
)
from bandscope.contracts.canvas import Line2D
from bandscope.contracts.data import DataKind, DataScope, DataSnapshot
from bandscope.contracts.ui import WorkspaceContext
from tests.builtin.test_slice_calibration_tool import (
    _FakeOverlayLayer,
    _make_axis,
    _make_source_snapshot,
    _pointer,
)

CURVE_SERVICE_ID = "builtin.spectral_analysis.curve_pages"


def _mirror(values):
    arr = np.asarray(values, dtype=np.float64).copy()
    finite = arr[np.isfinite(arr)]
    if finite.size == 0:
        return arr
    low, high = float(finite.min()), float(finite.max())
    return (low + high) - arr


def _make_curve_snapshot(
    x_physical,
    y_values,
    *,
    source_id="src-a",
    page_id="page-1",
    e_flipped=False,
    x_unit="eV",
    x_label="Energy (eV)",
    y_label="Intensity (a.u.)",
    x_axis_key="E",
    axis_role=None,
    generation=1,
):
    x_arr = np.asarray(x_physical, dtype=np.float64).reshape(-1)
    display_x = _mirror(x_arr) if e_flipped else x_arr.copy()
    y_arr = np.asarray(y_values, dtype=np.float64).reshape(-1)
    return DataSnapshot(
        scope=DataScope.DISPLAYED_CURRENT,
        kind=DataKind.CURVE_1D,
        source_id=str(source_id or ""),
        array=y_arr,
        axes=(
            _make_axis(str(axis_role or x_axis_key), display_x, x_unit, x_label, flipped=bool(e_flipped)),
            _make_axis("Intensity", np.arange(y_arr.size, dtype=np.float64), "", y_label),
        ),
        data_generation=int(generation),
        page_id=str(page_id),
        e_flipped=bool(e_flipped),
        metadata={"x_axis_key": str(x_axis_key), "xlabel": x_label, "ylabel": y_label},
    )


def _make_page(page_kind, params, *, page_id="page-1", source_id="src-a"):
    return SimpleNamespace(
        page_id=str(page_id),
        page_kind=str(page_kind),
        source_id=str(source_id or ""),
        provenance={"params": copy.deepcopy(dict(params or {}))},
    )


def _single_page_params(page_x, y, *, axis_key="E", e_flipped=False):
    return {
        "source_page_id": "home-1",
        "x_axis_key": axis_key,
        "e_flipped": bool(e_flipped),
        "base_curve": {
            "curve_kind": "builtin:edc_curve",
            "curve_id": "main",
            "title": "EDC",
            "xlabel": "Energy (eV)",
            "x_axis_key": axis_key,
            "x_data": [float(v) for v in np.asarray(page_x, dtype=np.float64)],
            "y_data": [float(v) for v in np.asarray(y, dtype=np.float64)],
        },
    }


def _service_payload(
    page_kind,
    source_id,
    curves,
    *,
    x_axis_key="E",
    x_unit="eV",
    e_flipped=False,
    recomputable=False,
    x_match_policy="shared",
    base_curve_id=None,
    view=None,
):
    normalized = []
    for index, curve in enumerate(curves):
        x_arr = np.asarray(curve["x_data"], dtype=np.float64).reshape(-1)
        y_arr = np.asarray(
            curve.get("y_data") if curve.get("y_data") is not None else np.zeros(x_arr.size),
            dtype=np.float64,
        ).reshape(-1)
        normalized.append(
            {
                "curve_id": str(curve.get("curve_id") or f"curve-{index}"),
                "is_base": bool(curve.get("is_base", False)),
                "label": str(curve.get("label") or f"Curve {index + 1}"),
                "x_data": [float(v) for v in x_arr],
                "y_data": [float(v) for v in y_arr],
                "source_id": str(curve.get("source_id", source_id) or ""),
                "recomputable": bool(curve.get("recomputable", recomputable)),
            }
        )
    if base_curve_id is None:
        base = next((c for c in normalized if c["is_base"]), normalized[0] if normalized else None)
        base_curve_id = base["curve_id"] if base is not None else None
    return {
        "ok": True,
        "code": "ok",
        "message": "ok",
        "page_id": "page-1",
        "page_kind": str(page_kind),
        "view": str(view or ("1d" if len(normalized) == 1 else "curves")),
        "x_axis_key": str(x_axis_key),
        "x_unit": str(x_unit),
        "e_flipped": bool(e_flipped),
        "recomputable": bool(recomputable),
        "x_match_policy": str(x_match_policy),
        "base_curve_id": base_curve_id,
        "source_id": str(source_id or "") or None,
        "curves": normalized,
    }


class _FakeCurveService:
    def __init__(self, payload):
        self.payload = copy.deepcopy(payload)
        self.fail_read = None
        self.fail_write = None
        self.write_calls = []
        self.order = None

    def read_curve_axes(self, page_id):
        if self.fail_read is not None:
            return dict(self.fail_read)
        return copy.deepcopy(self.payload)

    def write_curve_x(self, page_id, curves, x_unit):
        self.write_calls.append(
            {
                "page_id": str(page_id),
                "curves": copy.deepcopy(list(curves)),
                "x_unit": str(x_unit),
            }
        )
        if self.order is not None:
            self.order.append("write")
        if self.fail_write is not None:
            return dict(self.fail_write)
        by_id = {str(c.get("curve_id")): c for c in self.payload.get("curves") or []}
        for change in curves:
            target = by_id.get(str(change.get("curve_id")))
            if target is not None:
                target["x_data"] = [float(v) for v in change.get("x_data") or []]
        return {"ok": True, "code": "ok", "message": "ok"}


class _FakeCurveWorkspace:
    def __init__(self, page, runtime):
        self.page = page
        self.runtime = runtime
        self.page_updates = []
        self.fail_updates = 0

    def active_view(self):
        return SimpleNamespace(view_id="view-1", page_id=self.page.page_id)

    def get_page(self, page_id):
        if str(page_id) != str(self.page.page_id):
            return None
        return self.page

    def list_views(self):
        return []

    def update_page_params(self, page_id, params, *, recompute=True):
        updates = copy.deepcopy(dict(params or {}))
        self.page_updates.append(
            {"page_id": str(page_id), "params": updates, "recompute": bool(recompute)}
        )
        self.runtime.order.append("page")
        if self.fail_updates:
            self.fail_updates -= 1
            return SimpleNamespace(ok=False, code="update_failed", message="页面参数写入失败。")
        provenance = dict(self.page.provenance or {})
        merged = dict(provenance.get("params") or {})
        merged.update(copy.deepcopy(updates))
        self.page = SimpleNamespace(
            page_id=self.page.page_id,
            page_kind=self.page.page_kind,
            source_id=self.page.source_id,
            provenance={**provenance, "params": merged},
        )
        self.runtime.page = self.page
        self.runtime._sync_view_from_page()
        return SimpleNamespace(ok=True, code="ok", message="ok")


class _CurveFakeRuntime:
    def __init__(self, source_snap, view_snap, page, *, service=None):
        self.source_snap = source_snap
        self.view_snap = view_snap
        self.page = page
        self.page_kind = page.page_kind
        self.layer = _FakeOverlayLayer()
        self.calls = []
        self.notices = []
        self.order = []
        self.fail_source = None
        self.service = service
        self.workspace = _FakeCurveWorkspace(page, self)
        self._workspace = self.workspace
        self._canvas = SimpleNamespace(
            capture_view_snapshot=lambda vid: self.view_snap,
            acquire_overlay_layer=lambda vid, lid, z_order=85: self.layer,
            activate_tool=lambda vid, tid: True,
            deactivate_tool=lambda vid, reason="": None,
        )
        self._ctx = SimpleNamespace(get_service=self._get_service)

    def _get_service(self, service_id, *, required=False):
        if str(service_id) == CURVE_SERVICE_ID:
            return self.service
        return None

    @staticmethod
    def _page_params(page):
        provenance = getattr(page, "provenance", None)
        if isinstance(provenance, dict):
            params = provenance.get("params")
            if isinstance(params, dict):
                return dict(params)
        return {}

    def _main_window_parent(self, explicit=None):
        return explicit

    def _notify(self, level, msg):
        self.notices.append((level, msg))

    def _source_snapshot(self, **_kwargs):
        if self.source_snap is None:
            raise ValueError("数据源不可用。")
        return self.source_snap

    def _sync_view_from_page(self):
        if self.view_snap is None:
            return
        params = self._page_params(self.page)
        base = params.get("base_curve")
        if not isinstance(base, dict) or base.get("x_data") is None:
            return
        x_values = np.asarray(base.get("x_data"), dtype=np.float64).reshape(-1)
        y_values = (
            np.asarray(base.get("y_data"), dtype=np.float64).reshape(-1)
            if base.get("y_data") is not None
            else np.asarray(self.view_snap.array, dtype=np.float64).reshape(-1)
        )
        source_id = str(
            getattr(self.source_snap, "source_id", "")
            or getattr(self.view_snap, "source_id", "")
            or getattr(self.page, "source_id", "")
        )
        flipped = bool(params.get("e_flipped", getattr(self.view_snap, "e_flipped", False)))
        axis_key = str(
            params.get("x_axis_key") or base.get("x_axis_key") or getattr(self.view_snap, "metadata", {}).get("x_axis_key") or "E"
        )
        self.view_snap = _make_curve_snapshot(
            x_values,
            y_values,
            source_id=source_id,
            page_id=str(self.page.page_id),
            e_flipped=flipped,
            x_axis_key=axis_key,
            generation=int(getattr(self.source_snap, "data_generation", 0) or 0),
        )

    def apply_axes_in_place(self, **kwargs):
        self.calls.append(dict(kwargs))
        self.order.append("source")
        if self.fail_source is not None:
            return dict(self.fail_source)
        axes = list(self.source_snap.axes)
        units = kwargs.get("units") or {}
        unit = units.get("E")
        old = axes[2]
        axes[2] = _make_axis("E", kwargs["e"], old.unit if unit is None else str(unit), old.label)
        self.source_snap = replace(
            self.source_snap,
            axes=tuple(axes),
            data_generation=int(self.source_snap.data_generation) + 1,
        )
        return {"ok": True, "code": "ok", "source_id": self.source_snap.source_id}


def _item_ids(items):
    return [str(getattr(item, "id", None) or getattr(item, "hit_id", "")) for item in items]


def _handles(items):
    return {
        str(getattr(item, "hit_id", "")): tuple(getattr(item, "data_xy", ()))
        for item in items
        if getattr(item, "hit_id", None)
    }


def _source_for_controller():
    return _make_source_snapshot(
        kx=np.linspace(0.0, 1.0, 5),
        ky=np.linspace(0.0, 1.0, 4),
        e=np.linspace(-1.0, 1.0, 9),
        unit_e="eV",
        source_id="src-a",
        generation=1,
    )


def _single_setup(*, axis_key="E", e_flipped=False, y=None, page_x=None, source_snap="default"):
    if source_snap == "default":
        source = _source_for_controller()
    else:
        source = source_snap
    source_e = np.asarray(source.axes[2].values, dtype=np.float64) if source is not None else np.linspace(-1.0, 1.0, 9)
    if page_x is None:
        page_x = source_e[1:7]
    page_y = np.arange(1.0, 1.0 + len(page_x)) if y is None else np.asarray(y, dtype=np.float64)
    params = _single_page_params(page_x, page_y, axis_key=axis_key, e_flipped=e_flipped)
    params["base_curve"]["curve_kind"] = "builtin:edc_curve"
    source_id = str(getattr(source, "source_id", "") or "") if source is not None else ""
    page = _make_page("builtin:edc_curve", params, source_id=source_id)
    view = _make_curve_snapshot(
        page_x,
        page_y,
        source_id=source_id,
        page_id="page-1",
        e_flipped=e_flipped,
        x_axis_key=axis_key,
        generation=int(getattr(source, "data_generation", 1) or 1) if source is not None else 1,
    )
    return source, view, page, page_x, page_y


class Curve1DGeometryAndContextTests(unittest.TestCase):
    def test_snapshot_same_batch_and_flip_mirror(self):
        src = _source_for_controller()
        source_e = np.asarray(src.axes[2].values, dtype=np.float64)
        page_x = source_e[2:6]
        y = np.array([1.0, 2.0, 3.0, 4.0])
        view = _make_curve_snapshot(page_x, y, e_flipped=True, x_unit="eV")
        self.assertTrue(is_curve_1d_snapshot(view))
        self.assertEqual(curve_snapshot_axis_key(view), "E")
        binding = curve_page_from_snapshot(view, page_kind="builtin:edc_curve")
        self.assertTrue(binding["e_flipped"])
        np.testing.assert_allclose(binding["curves"][0]["x_data"], page_x, atol=1e-12)
        ctx = build_curve_context(binding, src, view_id="v1", page_id="p1")
        self.assertEqual(ctx.plane, "1d")
        self.assertEqual(ctx.h_role, "E")
        self.assertTrue(ctx.h_enabled)
        self.assertFalse(ctx.v_enabled)
        self.assertEqual(ctx.v_disabled_reason, CURVE_V_AXIS_DISABLED_REASON)
        self.assertFalse(ctx.can_three_point)
        self.assertTrue(ctx.e_flipped)
        self.assertEqual(ctx.h_range, (2, 5))
        np.testing.assert_allclose(ctx.h_values, source_e)
        np.testing.assert_allclose(ctx.h_view_values, _mirror(page_x))
        self.assertEqual(ctx.h_unit, "eV")
        self.assertEqual(ctx.source_id, "src-a")
        self.assertEqual(ctx.page_id, "p1")
        self.assertEqual(ctx.data_generation, 1)
        self.assertTrue(ctx.curve_page["base_matches_source"])
        self.assertEqual(ctx.curve_page["base_match_range"], (2, 5))
        # 显示坐标 ↔ 来源序号往返（E 翻转镜像显示）。
        display_x = float(_mirror(page_x)[1])  # 来源序号 3
        dx, dy = ctx.source_index_to_display_data(3.0, 0.5)
        self.assertAlmostEqual(dx, display_x, places=9)
        self.assertAlmostEqual(dy, 2.5, places=9)
        ih, _iv = ctx.display_data_to_source_index(display_x, 2.0)
        self.assertAlmostEqual(ih, 3.0, places=9)

    def test_descending_source_and_forward_subinterval(self):
        src = _make_source_snapshot(
            kx=np.linspace(0.0, 1.0, 5),
            ky=np.linspace(0.0, 1.0, 4),
            e=np.linspace(1.0, -1.0, 9),
            unit_e="eV",
        )
        source_e = np.asarray(src.axes[2].values, dtype=np.float64)
        page_x = source_e[1:5]
        view = _make_curve_snapshot(page_x, np.array([0.0, 1.0, 2.0, 3.0]))
        binding = curve_page_from_snapshot(view, page_kind="builtin:energy_dos")
        ctx = build_curve_context(binding, src)
        self.assertEqual(ctx.h_range, (1, 4))
        np.testing.assert_allclose(ctx.h_values, source_e)
        self.assertEqual(int(np.argmin(np.abs(ctx.h_values))), 4)
        # 零点落在页面显示窗之外（来源序号 4 不在 [1,4] 内？在窗内，索引 4 是端点）。
        self.assertAlmostEqual(ctx.effective_zero_source_index(AXIS_HORIZONTAL), 4.0, places=9)

    def test_not_same_batch_and_no_source_use_page_axis(self):
        src = _source_for_controller()
        page_x = np.array([-0.37, -0.11, 0.16, 0.42, 0.71])
        view = _make_curve_snapshot(page_x, np.arange(5.0))
        binding = curve_page_from_snapshot(view)
        ctx = build_curve_context(binding, src)
        self.assertFalse(ctx.curve_page["base_matches_source"])
        self.assertEqual(ctx.h_range, (0, 4))
        np.testing.assert_allclose(ctx.h_values, page_x)
        np.testing.assert_allclose(ctx.h_view_values, page_x)
        ctx_no_source = build_curve_context(binding, None)
        self.assertFalse(ctx_no_source.curve_page["base_matches_source"])
        self.assertEqual(ctx_no_source.source_id, "")
        np.testing.assert_allclose(ctx_no_source.h_values, page_x)

    def test_match_tolerance_and_order(self):
        full = np.linspace(-1.0, 1.0, 9)
        self.assertEqual(match_curve_axis_interval(full[2:6], full), (2, 5))
        tolerance = max(1e-9, 1e-7 * max(float(np.max(np.abs(full))), 1.0))
        within = full[2:6] + 0.5 * tolerance
        self.assertEqual(match_curve_axis_interval(within, full), (2, 5))
        outside = full[2:6] + 10.0 * tolerance
        self.assertIsNone(match_curve_axis_interval(outside, full))
        self.assertIsNone(match_curve_axis_interval(full[2:6][::-1], full))
        self.assertIsNone(match_curve_axis_interval(full[2:7], full[2:6]))
        self.assertIsNone(match_curve_axis_interval([], full))
        self.assertIsNone(match_curve_axis_interval([np.nan], full))

    def test_curve_line_bounds_ignore_nonfinite_values_and_expand_flat_ranges(self):
        for ys, expected in (
            ([1.0, np.nan, np.inf, 5.0], (1.0, 5.0)),
            ([np.nan, np.nan], (0.0, 1.0)),
            ([7.0, 7.0], (6.0, 8.0)),
        ):
            with self.subTest(y=ys):
                view = _make_curve_snapshot(np.arange(len(ys)), ys)
                ctx = build_curve_context(curve_page_from_snapshot(view))
                self.assertEqual(ctx.display_bounds()[2:], expected)

    def test_service_binding_and_non_energy_rejection(self):
        src = _source_for_controller()
        source_e = np.asarray(src.axes[2].values, dtype=np.float64)
        base_x = source_e[1:7]
        overlay_x = source_e[2:8]
        payload = _service_payload(
            "builtin:curve_comparison_1d",
            "src-a",
            [
                {"curve_id": "overlay", "x_data": overlay_x, "y_data": np.ones(6), "source_id": "src-b"},
                {"curve_id": "base", "x_data": base_x, "y_data": np.arange(6.0), "source_id": "src-a"},
            ],
            base_curve_id="base",
            x_match_policy="shared",
            e_flipped=True,
        )
        binding = curve_page_from_service(payload, page_kind="builtin:curve_comparison_1d")
        self.assertEqual(binding["base_curve_id"], "base")
        self.assertEqual([c["is_base"] for c in binding["curves"]], [False, True])
        ctx = build_curve_context(binding, src, view_id="v", page_id="p")
        self.assertEqual(ctx.h_range, (1, 6))
        # 两条曲线的采样区间不同，横轴仍按同一组极值镜像。重叠能量须对齐。
        mirror = min(base_x.min(), overlay_x.min()) + max(base_x.max(), overlay_x.max())
        np.testing.assert_allclose(ctx.h_view_values, mirror - base_x)
        np.testing.assert_allclose(binding["curves"][0]["x_display"], mirror - overlay_x)
        np.testing.assert_allclose(binding["curves"][0]["x_display"][:-1], ctx.h_view_values[1:])
        self.assertAlmostEqual(ctx.display_data_to_source_index(mirror - base_x[2], 1.0)[0], 3.0)
        ranges = {c["curve_id"]: c["matched_range"] for c in ctx.curve_page["curves"]}
        self.assertEqual(ranges["base"], (1, 6))
        self.assertEqual(ranges["overlay"], (2, 7))
        self.assertTrue(ctx.curve_page["base_matches_source"])

        bad = dict(payload)
        bad["x_axis_key"] = "delay"
        with self.assertRaises(ValueError):
            curve_page_from_service(bad, page_kind="builtin:curve_comparison_1d")
        failed = dict(payload)
        failed["ok"] = False
        failed["message"] = "page_not_found"
        with self.assertRaises(ValueError):
            curve_page_from_service(failed)
        empty = dict(payload)
        empty["curves"] = []
        with self.assertRaises(ValueError):
            curve_page_from_service(empty)

    def test_non_curve_and_non_energy_snapshot(self):
        src = _source_for_controller()
        map_view = _make_axis("E", np.linspace(-1, 1, 5), "eV", "E")
        self.assertFalse(is_curve_1d_snapshot(None))
        self.assertFalse(
            is_curve_1d_snapshot(
                DataSnapshot(
                    scope=DataScope.DISPLAYED_CURRENT,
                    kind=DataKind.MAP_2D,
                    source_id="src-a",
                    array=np.zeros((2, 2), dtype=np.float32),
                    axes=(map_view, map_view),
                    data_generation=0,
                )
            )
        )
        delay_view = _make_curve_snapshot(
            np.linspace(0.0, 1.0, 5), np.arange(5.0), x_axis_key="delay", axis_role="delay"
        )
        self.assertTrue(is_curve_1d_snapshot(delay_view))
        self.assertEqual(curve_snapshot_axis_key(delay_view), "DELAY")
        with self.assertRaises(ValueError):
            curve_page_from_snapshot(delay_view, page_kind="builtin:edc_curve")


class Curve1DControllerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication(sys.argv[:1])

    def _single_controller(self, **kwargs):
        service = kwargs.pop("service", None)
        src, view, page, page_x, page_y = _single_setup(**kwargs)
        rt = _CurveFakeRuntime(src, view, page, service=service)
        ctrl = SliceCalibrationController(rt)
        self.addCleanup(ctrl.dispose)
        return src, view, page, page_x, page_y, rt, ctrl

    def _drag(self, ctrl, handle, x, y=0.0):
        ctrl.handle_pointer_event(_pointer("press", (float(x), float(y)), hit_handle=handle))
        ctrl.handle_pointer_event(_pointer("release", (float(x), float(y))))

    def test_lifecycle_mode_and_overlay_items(self):
        src, _view, _page, page_x, _y, rt, ctrl = self._single_controller()
        self.assertTrue(ctrl.can_activate_on_focused_view())
        ctrl.on_tool_activated("view-1")
        session = ctrl.session
        self.assertIsNotNone(session)
        self.assertEqual(session.mode, MODE_THREE_LINE)
        self.assertEqual(session.active_axis, AXIS_HORIZONTAL)
        ctx = session.context
        self.assertEqual(ctx.plane, "1d")
        self.assertEqual(ctx.h_range, (1, 6))
        self.assertEqual(ctx.source_id, "src-a")
        self.assertFalse(ctx.v_enabled)
        self.assertIsNone(session.three_point)
        self.assertEqual(set(session.axis_drafts), {AXIS_HORIZONTAL})
        self.assertCountEqual(
            _item_ids(rt.layer.saved),
            (LINE_REF_1, LINE_REF_2, LINE_ZERO, HANDLE_L1, HANDLE_L2, HANDLE_ZERO_LINE),
        )
        lines = {item.id: item for item in rt.layer.saved if isinstance(item, Line2D)}
        handles = _handles(rt.layer.saved)
        bottom, top = ctx.display_bounds()[2:]
        for line_id, handle_id, style in (
            (LINE_REF_1, HANDLE_L1, "solid"),
            (LINE_REF_2, HANDLE_L2, "solid"),
            (LINE_ZERO, HANDLE_ZERO_LINE, "dashed"),
        ):
            line = lines[line_id]
            x, y = handles[handle_id]
            self.assertEqual(line.start, (x, bottom))
            self.assertEqual(line.end, (x, top))
            self.assertEqual(line.style.line_style, style)
            self.assertAlmostEqual(y, (bottom + top) / 2)
        self.assertAlmostEqual(handles[HANDLE_ZERO_LINE][0], 0.0)
        # 默认浮框：间距浮框隐藏切轴按钮，零点浮框只显示一个坐标字段。
        self.assertTrue(ctrl.spacing_popup.axis_toggle_button.isHidden())
        self.assertTrue(ctrl.zero_popup.secondary_edit.isHidden())
        self.assertFalse(ctrl.zero_popup.primary_edit.isHidden())
        # 纵轴切换被拒绝。
        self.assertFalse(ctrl.toggle_axis())
        self.assertEqual(session.active_axis, AXIS_HORIZONTAL)
        # 退出清除未确认草稿。
        ctrl.on_tool_deactivated("view-1", reason="toolbar_toggle")
        self.assertIsNone(ctrl.session)

    def test_initial_reference_lines_clear_zero_without_moving_it(self):
        for first, flipped in ((3, False), (1, True)):
            with self.subTest(first=first, flipped=flipped):
                energy = np.asarray(_source_for_controller().axes[2].values)
                *_, rt, ctrl = self._single_controller(
                    page_x=energy[first:first + 5], e_flipped=flipped
                )
                ctrl.on_tool_activated("view-1")
                draft = ctrl.session.current_line_draft()
                self.assertAlmostEqual(draft.zero_src, 4.0)
                self.assertAlmostEqual(draft.l2_src - draft.l1_src, 2.0)
                self.assertTrue(first < draft.l1_src < draft.l2_src < first + 4)
                self.assertEqual(len({xy[0] for xy in _handles(rt.layer.saved).values()}), 3)

    def test_single_spacing_writes_page_then_source_and_zero_offscreen_anchor(self):
        src, _view, _page, page_x, page_y, rt, ctrl = self._single_controller()
        ctrl.on_tool_activated("view-1")
        source_e = np.asarray(src.axes[2].values, dtype=np.float64)
        # 只沿横轴拖动：纵坐标传入极端值应被忽略。
        self._drag(ctrl, HANDLE_L1, float(source_e[2]), 999.0)
        self._drag(ctrl, HANDLE_L2, float(source_e[5]), -999.0)
        draft = ctrl.session.current_line_draft()
        self.assertAlmostEqual(float(draft.l1_src), 2.0, places=9)
        self.assertAlmostEqual(float(draft.l2_src), 5.0, places=9)
        self.assertAlmostEqual(float(draft.distance_text), float(source_e[5] - source_e[2]), places=6)
        handles = _handles(rt.layer.saved)
        # 手柄始终位于各自竖线的中点，与该处的曲线强度无关。
        mid_y = 0.5 * (page_y.min() + page_y.max())
        self.assertAlmostEqual(handles[HANDLE_L1][0], float(source_e[2]), places=9)
        self.assertAlmostEqual(handles[HANDLE_L1][1], mid_y, places=9)
        self.assertAlmostEqual(handles[HANDLE_L2][0], float(source_e[5]), places=9)
        self.assertAlmostEqual(handles[HANDLE_L2][1], mid_y, places=9)
        ctrl._on_distance_edited("1.5")
        outcome = ctrl.confirm_spacing()
        self.assertTrue(outcome["ok"], outcome)
        # 先写本页、再提交来源。
        self.assertEqual(rt.order[:2], ["page", "source"])
        self.assertEqual(len(rt.workspace.page_updates), 1)
        updated_base = rt.workspace.page_updates[0]["params"]["base_curve"]
        self.assertEqual(len(updated_base["x_data"]), page_x.size)
        self.assertEqual(len(rt.calls), 1)
        call = rt.calls[0]
        self.assertEqual(call["kind"], "slice_spacing")
        self.assertEqual(call["source_id"], "src-a")
        self.assertEqual(call["page_id"], "page-1")
        self.assertEqual(call["expected_data_generation"], 1)
        self.assertIsNone(call.get("x"))
        new_e = np.asarray(call["e"], dtype=np.float64)
        self.assertEqual(new_e.size, source_e.size)
        # 目标距离 1.5 ÷ 3 个采样间隔 = 步长 0.5，保留升序方向，已确认零点（来源序号 4）仍为 0。
        np.testing.assert_allclose(np.diff(new_e), np.full(new_e.size - 1, 0.5), atol=1e-9)
        self.assertAlmostEqual(float(new_e[4]), 0.0, places=9)
        self.assertEqual((call["units"] or {}).get("E"), "eV")
        # 冻结副本横轴取来源新 E 轴同一段序号的值，并同步单位。
        np.testing.assert_allclose(updated_base["x_data"], new_e[1:7], atol=1e-12)
        self.assertEqual(updated_base.get("x_unit"), "eV")
        # 确认后上下文刷新且仍锁定单轴三线模式。
        self.assertEqual(ctrl.session.mode, MODE_THREE_LINE)
        refreshed = ctrl.session.context
        self.assertEqual(refreshed.h_range, (1, 6))
        np.testing.assert_allclose(refreshed.h_values, new_e)
        # 零点：把零点手柄拖到来源序号 5（当前显示窗内），确认后该处为 0 且步长保持 0.5。
        display_x_zero = float(refreshed.source_index_to_display_data(5.0, 0.5)[0])
        self._drag(ctrl, HANDLE_ZERO_LINE, display_x_zero, 0.0)
        zero_outcome = ctrl.confirm_zero()
        self.assertTrue(zero_outcome["ok"], zero_outcome)
        self.assertEqual(len(rt.calls), 2)
        zero_call = rt.calls[1]
        self.assertEqual(zero_call["kind"], "slice_zero")
        shifted = np.asarray(zero_call["e"], dtype=np.float64)
        self.assertAlmostEqual(float(shifted[5]), 0.0, places=9)
        np.testing.assert_allclose(np.diff(shifted), np.full(shifted.size - 1, 0.5), atol=1e-9)
        latest_base = rt.workspace.page_updates[-1]["params"]["base_curve"]
        np.testing.assert_allclose(latest_base["x_data"], shifted[1:7], atol=1e-12)

    def test_single_drag_clamps_x_and_uses_v_mid_for_nonfinite_y(self):
        source = _source_for_controller()
        source_e = np.asarray(source.axes[2].values, dtype=np.float64)
        page_x = source_e[1:5]
        y = np.array([1.0, np.nan, 3.0, 5.0])
        _src, _view, _page, page_x, _page_y, rt, ctrl = self._single_controller(source_snap=source, page_x=page_x, y=y)
        ctrl.on_tool_activated("view-1")
        # 拖到非有限纵坐标的采样处：手柄纵坐标取纵轴范围中点 (1+5)/2 = 3。
        self._drag(ctrl, HANDLE_L1, float(page_x[1]), 123.0)
        handles = _handles(rt.layer.saved)
        self.assertAlmostEqual(handles[HANDLE_L1][0], float(page_x[1]), places=9)
        self.assertAlmostEqual(handles[HANDLE_L1][1], 3.0, places=9)
        # 超出显示范围夹持到最大显示横坐标，且只沿横轴改变。
        self._drag(ctrl, HANDLE_L2, float(page_x[-1]) + 10.0, -50.0)
        draft = ctrl.session.current_line_draft()
        self.assertAlmostEqual(float(draft.l2_src), 4.0, places=9)
        handles = _handles(rt.layer.saved)
        self.assertAlmostEqual(handles[HANDLE_L2][0], float(page_x[-1]), places=9)
        self.assertAlmostEqual(handles[HANDLE_L2][1], 3.0, places=9)

    def test_single_source_failure_rolls_back_page_params(self):
        _src, _view, page, _page_x, _page_y, rt, ctrl = self._single_controller()
        original_base = copy.deepcopy(page.provenance["params"]["base_curve"])
        ctrl.on_tool_activated("view-1")
        rt.fail_source = {"ok": False, "code": "invalid_params", "message": "数据源已变化，请重新打开定标。"}
        outcome = ctrl.confirm_spacing()
        self.assertFalse(outcome["ok"])
        self.assertIsNotNone(ctrl.session)
        self.assertIn("数据源已变化", ctrl.spacing_popup.error_label.text())
        self.assertEqual(len(rt.workspace.page_updates), 2)
        rolled_back = rt.workspace.page_updates[1]["params"]["base_curve"]
        np.testing.assert_allclose(rolled_back["x_data"], original_base["x_data"])
        self.assertEqual(rolled_back["y_data"], original_base["y_data"])

    def test_single_page_write_failure_aborts_without_source(self):
        _src, _view, _page, _page_x, _page_y, rt, ctrl = self._single_controller()
        ctrl.on_tool_activated("view-1")
        rt.workspace.fail_updates = 1
        outcome = ctrl.confirm_spacing()
        self.assertFalse(outcome["ok"])
        self.assertEqual(len(rt.calls), 0)
        self.assertIsNotNone(ctrl.session)
        self.assertIn("页面参数写入失败", ctrl.spacing_popup.error_label.text())

    def test_single_rollback_failure_notifies_user(self):
        _src, _view, _page, _page_x, _page_y, rt, ctrl = self._single_controller()
        ctrl.on_tool_activated("view-1")
        rt.fail_source = {"ok": False, "code": "invalid_params", "message": "数据源已变化，请重新打开定标。"}
        original = rt.workspace.update_page_params
        state = {"calls": 0}

        def flaky(page_id, params, *, recompute=True):
            state["calls"] += 1
            if state["calls"] >= 2:
                return SimpleNamespace(ok=False, code="update_failed", message="回滚写入失败。")
            return original(page_id, params, recompute=recompute)

        rt.workspace.update_page_params = flaky
        outcome = ctrl.confirm_spacing()
        self.assertFalse(outcome["ok"])
        self.assertEqual(state["calls"], 2)
        self.assertTrue(
            any(CURVE_PAGE_ROLLBACK_FAILED_NOTICE in msg for _level, msg in rt.notices)
        )

    def test_single_not_same_batch_only_modifies_page_with_notice(self):
        source = _source_for_controller()
        page_x = np.linspace(-0.37, 0.51, 6)
        y = np.arange(1.0, 7.0)
        _src, _view, _page, page_x, _y, rt, ctrl = self._single_controller(source_snap=source, page_x=page_x, y=y)
        self.assertTrue(ctrl.can_activate_on_focused_view())
        ctrl.on_tool_activated("view-1")
        self.assertFalse(ctrl.session.context.curve_page["base_matches_source"])
        self.assertEqual(ctrl.session.context.h_range, (0, 5))
        # 两条间距线拖到页面序号 1 与 4（间隔 3），目标距离 1.2 → 步长 0.4。
        self._drag(ctrl, HANDLE_L1, float(page_x[1]), 0.0)
        self._drag(ctrl, HANDLE_L2, float(page_x[4]), 0.0)
        ctrl._on_distance_edited("1.2")
        outcome = ctrl.confirm_spacing()
        self.assertTrue(outcome["ok"], outcome)
        self.assertTrue(outcome.get("page_only"))
        self.assertEqual(len(rt.calls), 0)
        self.assertEqual(len(rt.workspace.page_updates), 1)
        new_page_x = np.asarray(rt.workspace.page_updates[0]["params"]["base_curve"]["x_data"], dtype=np.float64)
        self.assertEqual(new_page_x.size, page_x.size)
        np.testing.assert_allclose(np.diff(new_page_x), np.full(page_x.size - 1, 0.4), atol=1e-9)
        self.assertTrue(any(level == "warning" and msg == CURVE_PAGE_ONLY_NOTICE for level, msg in rt.notices))

    def test_single_no_source_generic_curve_only_page_with_notice(self):
        page_x = np.linspace(0.1, 1.1, 6)
        y = np.arange(1.0, 7.0)
        params = _single_page_params(page_x, y)
        params["base_curve"]["curve_kind"] = "builtin:generic_curve"
        page = _make_page("builtin:generic_curve", params, source_id="")
        view = _make_curve_snapshot(page_x, y, source_id="", page_id="page-1")
        rt = _CurveFakeRuntime(None, view, page, service=None)
        ctrl = SliceCalibrationController(rt)
        self.addCleanup(ctrl.dispose)
        self.assertTrue(ctrl.can_activate_on_focused_view())
        ctrl.on_tool_activated("view-1")
        draft = ctrl.session.current_line_draft()
        self.assertEqual(ctrl.session.context.source_id, "")
        draft.l1_src = 1.0
        draft.l2_src = 4.0
        draft.distance_text = "0.9"
        outcome = ctrl.confirm_spacing()
        self.assertTrue(outcome["ok"], outcome)
        self.assertEqual(len(rt.calls), 0)
        self.assertEqual(len(rt.workspace.page_updates), 1)
        self.assertTrue(any(msg == CURVE_PAGE_ONLY_NOTICE for _level, msg in rt.notices))

    def test_single_recomputable_submits_source_only(self):
        src = _source_for_controller()
        source_e = np.asarray(src.axes[2].values, dtype=np.float64)
        page_x = source_e[1:7]
        y = np.arange(1.0, 7.0)
        payload = _service_payload(
            "builtin:edc_curve",
            "src-a",
            [{"curve_id": "main", "is_base": True, "x_data": page_x, "y_data": y, "source_id": "src-a"}],
            recomputable=True,
            x_match_policy="per_curve",
            view="1d",
        )
        service = _FakeCurveService(payload)
        params = _single_page_params(page_x, y)
        page = _make_page("builtin:edc_curve", params, source_id="src-a")
        view = _make_curve_snapshot(page_x, y, source_id="src-a", page_id="page-1")
        rt = _CurveFakeRuntime(src, view, page, service=service)
        service.order = rt.order
        ctrl = SliceCalibrationController(rt)
        self.addCleanup(ctrl.dispose)
        ctrl.on_tool_activated("view-1")
        self.assertTrue(ctrl.session.context.curve_page["recomputable"])
        ctrl._on_distance_edited("1.8")
        outcome = ctrl.confirm_spacing()
        self.assertTrue(outcome["ok"], outcome)
        self.assertEqual(len(rt.calls), 1)
        self.assertEqual(rt.calls[0]["kind"], "slice_spacing")
        self.assertEqual(len(rt.workspace.page_updates), 0)
        self.assertEqual(len(service.write_calls), 0)

    def test_single_snapshot_missing_uses_service_fallback(self):
        src = _source_for_controller()
        source_e = np.asarray(src.axes[2].values, dtype=np.float64)
        page_x = source_e[1:7]
        y = np.arange(1.0, 7.0)
        payload = _service_payload(
            "builtin:edc_curve",
            "src-a",
            [{"curve_id": "main", "is_base": True, "x_data": page_x, "y_data": y, "source_id": "src-a"}],
            recomputable=False,
            view="1d",
        )
        service = _FakeCurveService(payload)
        params = _single_page_params(page_x, y)
        page = _make_page("builtin:edc_curve", params, source_id="src-a")
        rt = _CurveFakeRuntime(src, None, page, service=service)
        ctrl = SliceCalibrationController(rt)
        self.addCleanup(ctrl.dispose)
        self.assertTrue(ctrl.can_activate_on_focused_view())
        ctrl.on_tool_activated("view-1")
        self.assertIsNotNone(ctrl.session)
        self.assertEqual(ctrl.session.context.curve_page["origin"], "service")
        ctrl._on_distance_edited("1.5")
        outcome = ctrl.confirm_spacing()
        self.assertTrue(outcome["ok"], outcome)
        self.assertEqual(len(rt.calls), 1)
        self.assertEqual(len(rt.workspace.page_updates), 1)

    def test_single_snapshot_missing_and_service_absent_rejects_activation(self):
        src = _source_for_controller()
        page = _make_page("builtin:edc_curve", _single_page_params(np.linspace(-1, 1, 5), np.arange(5.0)), source_id="src-a")
        rt = _CurveFakeRuntime(src, None, page, service=None)
        ctrl = SliceCalibrationController(rt)
        self.addCleanup(ctrl.dispose)
        self.assertFalse(ctrl.can_activate_on_focused_view())
        ctrl.on_tool_activated("view-1")
        self.assertIsNone(ctrl.session)
        self.assertTrue(any(level == "warning" and "无法启用切片定标" in msg for level, msg in rt.notices))

    def test_single_non_energy_snapshot_rejected_on_activation(self):
        src = _source_for_controller()
        page_x = np.linspace(0.0, 1.0, 5)
        params = _single_page_params(page_x, np.arange(5.0), axis_key="delay")
        page = _make_page("builtin:edc_curve", params, source_id="src-a")
        view = _make_curve_snapshot(page_x, np.arange(5.0), source_id="src-a", page_id="page-1", x_axis_key="delay", axis_role="delay")
        rt = _CurveFakeRuntime(src, view, page, service=None)
        ctrl = SliceCalibrationController(rt)
        self.addCleanup(ctrl.dispose)
        self.assertFalse(ctrl.can_activate_on_focused_view())
        ctrl.on_tool_activated("view-1")
        self.assertIsNone(ctrl.session)
        self.assertTrue(any(level == "warning" and "无法启用切片定标" in msg for level, msg in rt.notices))

    def test_single_offscreen_zero_arrow_and_drag_back(self):
        source = _source_for_controller()
        source_e = np.asarray(source.axes[2].values, dtype=np.float64)
        page_x = source_e[5:9]  # 全部为正，物理零点（来源序号 4）在显示窗外。
        y = np.arange(1.0, 1.0 + page_x.size)
        _src, _view, _page, page_x, _y, rt, ctrl = self._single_controller(source_snap=source, page_x=page_x, y=y)
        ctrl.on_tool_activated("view-1")
        ids = _item_ids(rt.layer.saved)
        self.assertIn(HANDLE_ZERO_ARROW, ids)
        self.assertNotIn(HANDLE_ZERO_LINE, ids)
        self.assertNotIn(LINE_ZERO, ids)
        self.assertEqual(ctrl.session.current_line_draft().zero_src, 4.0)
        # 拖动边缘箭头进入显示窗（页面局部序号 1 → 来源序号 6）。
        self._drag(ctrl, HANDLE_ZERO_ARROW, float(page_x[1]), 0.0)
        self.assertAlmostEqual(float(ctrl.session.current_line_draft().zero_src), 6.0, places=9)
        ids = _item_ids(rt.layer.saved)
        self.assertIn(HANDLE_ZERO_LINE, ids)
        self.assertNotIn(HANDLE_ZERO_ARROW, ids)
        self.assertIn(LINE_ZERO, ids)
        outcome = ctrl.confirm_zero()
        self.assertTrue(outcome["ok"], outcome)
        shifted = np.asarray(rt.calls[0]["e"], dtype=np.float64)
        self.assertAlmostEqual(float(shifted[6]), 0.0, places=9)
        latest_base = rt.workspace.page_updates[-1]["params"]["base_curve"]
        np.testing.assert_allclose(latest_base["x_data"], shifted[5:9], atol=1e-12)

    def test_single_e_flipped_display_drag_maps_back_to_physical_index(self):
        src = _source_for_controller()
        source_e = np.asarray(src.axes[2].values, dtype=np.float64)
        page_x = source_e[1:7]
        y = np.arange(1.0, 7.0)
        _src, _view, _page, page_x, _y, rt, ctrl = self._single_controller(e_flipped=True)
        ctrl.on_tool_activated("view-1")
        ctx = ctrl.session.context
        self.assertTrue(ctx.e_flipped)
        display_x = _mirror(page_x)
        np.testing.assert_allclose(ctx.h_view_values, display_x)
        handles = _handles(rt.layer.saved)
        # 来源序号 4（页面局部 3）的显示横坐标为镜像后的值。
        self.assertIn(HANDLE_ZERO_LINE, handles)
        self.assertAlmostEqual(handles[HANDLE_ZERO_LINE][0], float(display_x[3]), places=9)
        self._drag(ctrl, HANDLE_L1, float(display_x[1]), 0.0)
        self._drag(ctrl, HANDLE_L2, float(display_x[4]), 0.0)
        draft = ctrl.session.current_line_draft()
        self.assertAlmostEqual(float(draft.l1_src), 2.0, places=9)
        self.assertAlmostEqual(float(draft.l2_src), 5.0, places=9)
        self.assertAlmostEqual(float(draft.distance_text), float(abs(source_e[5] - source_e[2])), places=6)
        ctrl._on_distance_edited("1.2")
        outcome = ctrl.confirm_spacing()
        self.assertTrue(outcome["ok"], outcome)
        updated_base = rt.workspace.page_updates[0]["params"]["base_curve"]
        np.testing.assert_allclose(updated_base["x_data"], np.asarray(rt.calls[0]["e"])[1:7], atol=1e-12)


class CurveCollectionCalibrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication(sys.argv[:1])

    def _collection_controller(self, *, page_kind="builtin:curve_comparison_1d", policy="shared", recomputable=False, e_flipped=False, page_base=None, overlays=None, source_id="src-a", service=True):
        src = _source_for_controller()
        source_e = np.asarray(src.axes[2].values, dtype=np.float64)
        base_x = source_e[1:7] if page_base is None else np.asarray(page_base, dtype=np.float64)
        base_y = np.arange(1.0, 1.0 + base_x.size)
        curves = [{"curve_id": "base", "is_base": True, "label": "Base", "x_data": base_x, "y_data": base_y, "source_id": "src-a"}]
        if overlays is None:
            overlays = [{"curve_id": "overlay-a", "label": "Overlay A", "x_data": base_x, "y_data": base_y + 1.0, "source_id": "src-a"}]
        curves.extend(overlays)
        payload = _service_payload(
            page_kind,
            source_id,
            curves,
            x_match_policy=policy,
            recomputable=recomputable,
            e_flipped=e_flipped,
        )
        svc = _FakeCurveService(payload) if service else None
        params = {
            "base_curve": {"x_axis_key": "E", "xlabel": "Energy (eV)"},
            "x_match_policy": policy,
        }
        page = _make_page(page_kind, params, source_id=source_id)
        rt = _CurveFakeRuntime(src, None, page, service=svc)
        if svc is not None:
            svc.order = rt.order
        ctrl = SliceCalibrationController(rt)
        self.addCleanup(ctrl.dispose)
        return src, rt, svc, ctrl

    def _drag_range(self, ctrl, svc, x1, x2):
        page_x = np.asarray(svc.payload["curves"][0]["x_data"], dtype=np.float64)
        # 通过当前上下文把目标物理横坐标转为显示横坐标（含 E 翻转）。
        ctx = ctrl.session.context
        idx1 = ctx.physical_to_source_index(AXIS_HORIZONTAL, float(x1)) if ctx.curve_page["base_matches_source"] else None
        if idx1 is None:
            local1 = int(np.argmin(np.abs(page_x - float(x1))))
            local2 = int(np.argmin(np.abs(page_x - float(x2))))
            dx1 = float(ctx.h_view_values[local1])
            dx2 = float(ctx.h_view_values[local2])
        else:
            dx1 = float(ctx.source_index_to_display_data(idx1, 0.5)[0])
            idx2 = ctx.physical_to_source_index(AXIS_HORIZONTAL, float(x2))
            dx2 = float(ctx.source_index_to_display_data(idx2, 0.5)[0])
        self._drag_handle(ctrl, HANDLE_L1, dx1)
        self._drag_handle(ctrl, HANDLE_L2, dx2)

    def _drag_handle(self, ctrl, handle, x):
        ctrl.handle_pointer_event(_pointer("press", (float(x), 0.0), hit_handle=handle))
        ctrl.handle_pointer_event(_pointer("release", (float(x), 0.0)))

    def test_missing_service_rejects_collection_activation(self):
        _src, rt, svc, ctrl = self._collection_controller(service=False)
        self.assertFalse(ctrl.can_activate_on_focused_view())
        ctrl.on_tool_activated("view-1")
        self.assertIsNone(ctrl.session)
        self.assertTrue(any(level == "warning" and "无法启用切片定标" in msg for level, msg in rt.notices))

    def test_non_energy_collection_rejected(self):
        src = _source_for_controller()
        source_e = np.asarray(src.axes[2].values, dtype=np.float64)
        payload = _service_payload(
            "builtin:curve_comparison_1d",
            "src-a",
            [{"curve_id": "base", "is_base": True, "x_data": source_e[1:7], "y_data": np.ones(6)}],
            x_axis_key="delay",
        )
        svc = _FakeCurveService(payload)
        page = _make_page("builtin:curve_comparison_1d", {"base_curve": {"x_axis_key": "delay"}}, source_id="src-a")
        rt = _CurveFakeRuntime(src, None, page, service=svc)
        ctrl = SliceCalibrationController(rt)
        self.addCleanup(ctrl.dispose)
        self.assertFalse(ctrl.can_activate_on_focused_view())
        ctrl.on_tool_activated("view-1")
        self.assertIsNone(ctrl.session)
        self.assertTrue(any(level == "warning" and "无法启用切片定标" in msg for level, msg in rt.notices))

    def test_shared_same_batch_syncs_whole_page_then_source(self):
        src, rt, svc, ctrl = self._collection_controller(policy="shared")
        source_e = np.asarray(src.axes[2].values, dtype=np.float64)
        self.assertTrue(ctrl.can_activate_on_focused_view())
        ctrl.on_tool_activated("view-1")
        self.assertEqual(ctrl.session.mode, MODE_THREE_LINE)
        ctx = ctrl.session.context
        self.assertEqual(ctx.h_range, (1, 6))
        # 无视口服务时，纵向范围也要包含强度更高的叠加曲线。
        self.assertEqual(ctx.display_bounds()[2:], (1.0, 7.0))
        self.assertEqual(_handles(rt.layer.saved)[HANDLE_L1][1], 4.0)
        self.assertTrue(ctx.curve_page["base_matches_source"])
        # 两条间距线拖到来源序号 2 与 5（间隔 3），目标距离 1.5 → 步长 0.5。
        self._drag_handle(ctrl, HANDLE_L1, float(source_e[2]))
        self._drag_handle(ctrl, HANDLE_L2, float(source_e[5]))
        ctrl._on_distance_edited("1.5")
        outcome = ctrl.confirm_spacing()
        self.assertTrue(outcome["ok"], outcome)
        self.assertEqual(rt.order[:2], ["write", "source"])
        self.assertEqual(len(svc.write_calls), 1)
        write_call = svc.write_calls[0]
        self.assertEqual(write_call["page_id"], "page-1")
        self.assertEqual(write_call["x_unit"], "eV")
        written_ids = [item["curve_id"] for item in write_call["curves"]]
        self.assertEqual(written_ids, ["base", "overlay-a"])
        new_e = np.asarray(rt.calls[0]["e"], dtype=np.float64)
        np.testing.assert_allclose(np.diff(new_e), np.full(new_e.size - 1, 0.5), atol=1e-9)
        self.assertAlmostEqual(float(new_e[4]), 0.0, places=9)
        for item in write_call["curves"]:
            np.testing.assert_allclose(item["x_data"], new_e[1:7], atol=1e-12)
        self.assertEqual(rt.calls[0]["source_id"], "src-a")
        self.assertEqual(rt.calls[0]["expected_data_generation"], 1)

    def test_shared_other_source_overlay_synced_with_common_axis(self):
        src_e = np.linspace(-1.0, 1.0, 9)
        overlays = [
            {
                "curve_id": "overlay-b",
                "label": "Other source",
                "x_data": src_e[1:7],
                "y_data": np.ones(6),
                "source_id": "src-b",
            }
        ]
        src, rt, svc, ctrl = self._collection_controller(policy="shared", overlays=overlays)
        ctrl.on_tool_activated("view-1")
        ctx = ctrl.session.context
        ranges = {c["curve_id"]: c["matched_range"] for c in ctx.curve_page["curves"]}
        self.assertEqual(ranges["base"], (1, 6))
        self.assertEqual(ranges["overlay-b"], (1, 6))
        self._drag_handle(ctrl, HANDLE_L1, float(src_e[2]))
        self._drag_handle(ctrl, HANDLE_L2, float(src_e[5]))
        ctrl._on_distance_edited("1.5")
        outcome = ctrl.confirm_spacing()
        self.assertTrue(outcome["ok"], outcome)
        write = svc.write_calls[0]
        self.assertEqual([c["curve_id"] for c in write["curves"]], ["base", "overlay-b"])
        new_e = np.asarray(rt.calls[0]["e"], dtype=np.float64)
        for item in write["curves"]:
            np.testing.assert_allclose(item["x_data"], new_e[1:7], atol=1e-12)
        self.assertEqual(rt.calls[0]["source_id"], "src-a")

    def test_per_curve_only_base_curve_updated(self):
        source_e = np.linspace(-1.0, 1.0, 9)
        src, rt, svc, ctrl = self._collection_controller(
            policy="per_curve",
            overlays=[
                {"curve_id": "overlay-a", "label": "Same source", "x_data": source_e[1:7], "y_data": np.ones(6), "source_id": "src-a"},
                {"curve_id": "overlay-b", "label": "Other source", "x_data": source_e[1:7], "y_data": np.ones(6), "source_id": "src-b"},
            ],
        )
        ctrl.on_tool_activated("view-1")
        self._drag_handle(ctrl, HANDLE_L1, float(source_e[2]))
        self._drag_handle(ctrl, HANDLE_L2, float(source_e[5]))
        ctrl._on_distance_edited("1.5")
        outcome = ctrl.confirm_spacing()
        self.assertTrue(outcome["ok"], outcome)
        self.assertEqual(len(svc.write_calls), 1)
        written_ids = [item["curve_id"] for item in svc.write_calls[0]["curves"]]
        self.assertEqual(written_ids, ["base"])
        new_e = np.asarray(rt.calls[0]["e"], dtype=np.float64)
        np.testing.assert_allclose(svc.write_calls[0]["curves"][0]["x_data"], new_e[1:7], atol=1e-12)
        by_id = {c["curve_id"]: c for c in svc.payload["curves"]}
        np.testing.assert_allclose(by_id["overlay-a"]["x_data"], source_e[1:7], atol=1e-12)
        np.testing.assert_allclose(by_id["overlay-b"]["x_data"], source_e[1:7], atol=1e-12)

    def test_per_curve_not_same_batch_only_base_written(self):
        _src, rt, svc, ctrl = self._collection_controller(policy="per_curve", page_base=np.linspace(-0.3, 0.8, 6))
        ctrl.on_tool_activated("view-1")
        self.assertFalse(ctrl.session.context.curve_page["base_matches_source"])
        ctrl._on_distance_edited("1.0")
        outcome = ctrl.confirm_spacing()
        self.assertTrue(outcome["ok"], outcome)
        self.assertEqual(len(rt.calls), 0)
        self.assertEqual(len(svc.write_calls), 1)
        self.assertEqual([c["curve_id"] for c in svc.write_calls[0]["curves"]], ["base"])
        self.assertTrue(any(msg == CURVE_PAGE_ONLY_NOTICE for _level, msg in rt.notices))

    def test_shared_not_same_batch_updates_all_page_curves(self):
        _src, rt, svc, ctrl = self._collection_controller(policy="shared", page_base=np.linspace(-0.3, 0.8, 6))
        ctrl.on_tool_activated("view-1")
        self.assertFalse(ctrl.session.context.curve_page["base_matches_source"])
        self._drag_handle(ctrl, HANDLE_L1, -0.3)
        self._drag_handle(ctrl, HANDLE_L2, 0.8)
        ctrl._on_distance_edited("1.1")
        outcome = ctrl.confirm_spacing()
        self.assertTrue(outcome["ok"], outcome)
        self.assertEqual(len(rt.calls), 0)
        self.assertEqual(len(svc.write_calls), 1)
        write = svc.write_calls[0]
        self.assertEqual([c["curve_id"] for c in write["curves"]], ["base", "overlay-a"])
        # 步长 1.1 / 5 = 0.22，保留页面横轴方向；整页所有曲线一起更新且值一致。
        first_x = np.asarray(write["curves"][0]["x_data"], dtype=np.float64)
        self.assertEqual(first_x.size, 6)
        np.testing.assert_allclose(np.diff(first_x), np.full(5, 0.22), atol=1e-9)
        for entry in write["curves"][1:]:
            np.testing.assert_allclose(entry["x_data"], first_x, atol=1e-12)
        self.assertTrue(any(msg == CURVE_PAGE_ONLY_NOTICE for _level, msg in rt.notices))

    def test_collection_recomputable_submits_source_only(self):
        src, rt, svc, ctrl = self._collection_controller(policy="shared", recomputable=True)
        source_e = np.asarray(src.axes[2].values, dtype=np.float64)
        ctrl.on_tool_activated("view-1")
        self.assertTrue(ctrl.session.context.curve_page["recomputable"])
        self._drag_handle(ctrl, HANDLE_L1, float(source_e[2]))
        self._drag_handle(ctrl, HANDLE_L2, float(source_e[5]))
        ctrl._on_distance_edited("1.5")
        outcome = ctrl.confirm_spacing()
        self.assertTrue(outcome["ok"], outcome)
        self.assertEqual(len(svc.write_calls), 0)
        self.assertEqual(len(rt.calls), 1)
        self.assertEqual(rt.calls[0]["kind"], "slice_spacing")

    def test_collection_write_failure_aborts_without_source(self):
        src, rt, svc, ctrl = self._collection_controller(policy="shared")
        source_e = np.asarray(src.axes[2].values, dtype=np.float64)
        ctrl.on_tool_activated("view-1")
        self._drag_handle(ctrl, HANDLE_L1, float(source_e[2]))
        self._drag_handle(ctrl, HANDLE_L2, float(source_e[5]))
        ctrl._on_distance_edited("1.5")
        svc.fail_write = {"ok": False, "code": "page_not_found", "message": "曲线页写入失败。"}
        outcome = ctrl.confirm_spacing()
        self.assertFalse(outcome["ok"])
        self.assertEqual(len(rt.calls), 0)
        self.assertIn("曲线页写入失败", ctrl.spacing_popup.error_label.text())

    def test_collection_source_failure_rolls_back_curves(self):
        src, rt, svc, ctrl = self._collection_controller(policy="shared")
        source_e = np.asarray(src.axes[2].values, dtype=np.float64)
        ctrl.on_tool_activated("view-1")
        self._drag_handle(ctrl, HANDLE_L1, float(source_e[2]))
        self._drag_handle(ctrl, HANDLE_L2, float(source_e[5]))
        ctrl._on_distance_edited("1.5")
        rt.fail_source = {"ok": False, "code": "invalid_params", "message": "数据源已变化，请重新打开定标。"}
        outcome = ctrl.confirm_spacing()
        self.assertFalse(outcome["ok"])
        self.assertIn("数据源已变化", ctrl.spacing_popup.error_label.text())
        self.assertEqual(len(svc.write_calls), 2)
        self.assertEqual(len(rt.calls), 1)
        # 第二次写入把曲线横轴恢复为旧值。
        for entry in svc.write_calls[1]["curves"]:
            np.testing.assert_allclose(entry["x_data"], source_e[1:7], atol=1e-12)

    def test_collection_rollback_restores_page_own_unit(self):
        src, rt, svc, ctrl = self._collection_controller(policy="shared")
        svc.payload["x_unit"] = ""  # 页面自身没有单位，来源 E 轴有单位
        source_e = np.asarray(src.axes[2].values, dtype=np.float64)
        ctrl.on_tool_activated("view-1")
        self.assertEqual(ctrl.session.context.curve_page["page_x_unit"], "")
        self._drag_handle(ctrl, HANDLE_L1, float(source_e[2]))
        self._drag_handle(ctrl, HANDLE_L2, float(source_e[5]))
        ctrl._on_distance_edited("1.5")
        ctrl._on_unit_edited("meV")
        rt.fail_source = {"ok": False, "code": "invalid_params", "message": "数据源已变化，请重新打开定标。"}
        outcome = ctrl.confirm_spacing()
        self.assertFalse(outcome["ok"])
        self.assertEqual(len(svc.write_calls), 2)
        self.assertEqual(svc.write_calls[0]["x_unit"], "meV")
        # 回滚按页面自身单位（无单位）写回，不把来源 E 轴单位带到页面上。
        self.assertEqual(svc.write_calls[1]["x_unit"], "")

    def test_collection_rollback_failure_notifies_user(self):
        src, rt, svc, ctrl = self._collection_controller(policy="shared")
        source_e = np.asarray(src.axes[2].values, dtype=np.float64)
        ctrl.on_tool_activated("view-1")
        self._drag_handle(ctrl, HANDLE_L1, float(source_e[2]))
        self._drag_handle(ctrl, HANDLE_L2, float(source_e[5]))
        ctrl._on_distance_edited("1.5")
        rt.fail_source = {"ok": False, "code": "invalid_params", "message": "数据源已变化，请重新打开定标。"}
        original_write = svc.write_curve_x
        state = {"calls": 0}

        def flaky(page_id, curves, x_unit):
            state["calls"] += 1
            if state["calls"] >= 2:
                return {"ok": False, "code": "page_write_failed", "message": "回滚写入失败。"}
            return original_write(page_id, curves, x_unit)

        svc.write_curve_x = flaky
        outcome = ctrl.confirm_spacing()
        self.assertFalse(outcome["ok"])
        self.assertEqual(state["calls"], 2)
        self.assertTrue(
            any(CURVE_PAGE_ROLLBACK_FAILED_NOTICE in msg for _level, msg in rt.notices)
        )

    def test_collection_zero_confirms_and_syncs(self):
        src, rt, svc, ctrl = self._collection_controller(policy="shared")
        source_e = np.asarray(src.axes[2].values, dtype=np.float64)
        ctrl.on_tool_activated("view-1")
        # 零点拖到来源序号 5 的显示横坐标（页面局部 4）。
        ctx = ctrl.session.context
        dx = float(ctx.source_index_to_display_data(5.0, 0.5)[0])
        self._drag_handle(ctrl, HANDLE_ZERO_LINE, dx)
        outcome = ctrl.confirm_zero()
        self.assertTrue(outcome["ok"], outcome)
        self.assertEqual(len(rt.calls), 1)
        self.assertEqual(rt.calls[0]["kind"], "slice_zero")
        shifted = np.asarray(rt.calls[0]["e"], dtype=np.float64)
        self.assertAlmostEqual(float(shifted[5]), 0.0, places=9)
        self.assertEqual(len(svc.write_calls), 1)
        for item in svc.write_calls[0]["curves"]:
            np.testing.assert_allclose(item["x_data"], shifted[1:7], atol=1e-12)


class Curve1DSlotPredicateTests(unittest.TestCase):
    def _slot(self):
        return _slot_contributions()[0]

    def test_when_visibility_matrix(self):
        item = self._slot()
        self.assertEqual(item.when.view_kinds, ("2d", "1d", "custom"))
        cases = (
            (("2d", "builtin:axis_integral", True), True),
            (("2d", "builtin:axis_integral_crop", True), True),
            (("2d", "builtin:path_slice", True), True),
            (("2d", "builtin:axis_integral", False), False),
            (("2d", "builtin:path_slice", False), False),
            (("2d", "builtin:home", True), False),
            (("1d", "builtin:edc_curve", False), True),
            (("1d", "builtin:energy_dos", False), True),
            (("1d", "builtin:generic_curve", False), True),
            (("1d", "builtin:edc_curve", True), True),
            (("1d", "builtin:slice_dos", True), False),
            (("1d", "builtin:home", True), False),
            (("custom", "builtin:curve_comparison_1d", False), True),
            (("custom", "builtin:log_curve", False), True),
            (("custom", "builtin:generic_curves", False), True),
            (("custom", "builtin:generic_map2d", True), False),
            (("3d", "builtin:home", True), False),
            (("empty", "", False), False),
        )
        for (view_kind, page_kind, has_source), expected in cases:
            with self.subTest(view_kind=view_kind, page_kind=page_kind, has_source=has_source):
                ctx = WorkspaceContext(view_kind=view_kind, page_kind=page_kind, has_source=has_source)
                self.assertIs(bool(item.when.matches(ctx)), expected)

    def test_enabled_when_checks_page_params_energy_axis(self):
        item = self._slot()
        self.assertIsNotNone(item.enabled_when)
        cases = (
            ("builtin:edc_curve", {"base_curve": {"x_axis_key": "E"}}, True),
            ("builtin:edc_curve", {"base_curve": {"x_axis_key": "delay"}}, False),
            ("builtin:edc_curve", {}, True),
            ("builtin:energy_dos", {"x_axis_key": "E"}, True),
            ("builtin:energy_dos", {"x_axis_key": "delay"}, False),
            ("builtin:energy_dos", {}, True),
            ("builtin:generic_curve", {"base_curve": {"x_axis_key": "E"}}, True),
            ("builtin:generic_curve", {"base_curve": {"x_axis_key": "X"}}, False),
            ("builtin:generic_curve", {"base_curve": {}}, True),
            ("builtin:curve_comparison_1d", {"base_curve": {"x_axis_key": "E"}}, True),
            ("builtin:curve_comparison_1d", {"comparison_kind": "slice_dos"}, False),
            ("builtin:curve_comparison_1d", {"comparison_kind": "edc_curve"}, True),
            ("builtin:log_curve", {"base_curve": {"x_axis_key": "delay"}}, False),
            ("builtin:generic_curves", {}, True),
            ("builtin:axis_integral", {}, True),
        )
        for page_kind, params, expected in cases:
            with self.subTest(page_kind=page_kind, params=params):
                ctx = WorkspaceContext(
                    view_kind="1d" if page_kind != "builtin:axis_integral" else "2d",
                    page_kind=page_kind,
                    has_source=True,
                    page_params=params,
                )
                self.assertIs(bool(item.enabled_when.matches(ctx)), expected)

    def test_page_axis_key_helper(self):
        self.assertEqual(
            page_axis_key_from_params("builtin:edc_curve", {"base_curve": {"x_axis_key": "E"}}), "E"
        )
        self.assertEqual(
            page_axis_key_from_params("builtin:curve_comparison_1d", {"comparison_kind": "slice_dos"}), "DELAY"
        )
        self.assertIsNone(page_axis_key_from_params("builtin:generic_curves", {}))
        self.assertIsNone(page_axis_key_from_params("builtin:axis_integral", {"x_axis_key": "X"}))


if __name__ == "__main__":
    unittest.main()
