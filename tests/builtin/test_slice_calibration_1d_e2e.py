# -*- coding: utf-8 -*-
"""横轴为 E 的 1D 曲线结果页三线定标端到端测试（真实内核、真实服务、真实画布视图）。"""
from __future__ import annotations

import copy
import json
import os
import sys
import tempfile
import unittest
import warnings
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("MPLBACKEND", "Agg")

import numpy as np
from PyQt5.QtCore import QCoreApplication, QEvent
from PyQt5.QtWidgets import QApplication

from bandscope.builtin.calibration.slice_geometry import CURVE_PAGE_ONLY_NOTICE, MODE_THREE_LINE
from bandscope.builtin.calibration.slice_tool import (
    HANDLE_L1,
    HANDLE_L2,
    HANDLE_ZERO_LINE,
    LINE_REF_1,
    LINE_REF_2,
    LINE_ZERO,
    TOOL_SLICE_CALIBRATION,
)
from bandscope.contracts.canvas import EventAction, Line2D, PointerEvent2D
from bandscope.contracts.services import CORE_CANVAS, CORE_DATA, CORE_SHELL, CORE_WORKSPACE
from bandscope.core.axis_interval import AxisInterval
from bandscope.core.crop_model import CropSelection
from bandscope.core.interval_binding import INTERVAL_KIND_TIME
from bandscope.kernel.lifecycle import KernelRuntime
from tests.integration._v2_slice_support import write_synthetic_4d
from tests.support.environment import isolate_runtime

SERVICE_ID = "builtin.spectral_analysis.curve_pages"
warnings.filterwarnings("ignore", message="Glyph .* missing from font")


def _mirror(values):
    arr = np.asarray(values, dtype=np.float64).copy()
    finite = arr[np.isfinite(arr)]
    if finite.size == 0:
        return arr
    low, high = float(finite.min()), float(finite.max())
    return (low + high) - arr


def _make_curve(curve_id, x, y, *, label=None, x_axis_key="E", is_base=False, source_id_override=None):
    curve = {
        "curve_kind": "builtin:edc_curve",
        "curve_id": str(curve_id),
        "title": label or curve_id,
        "source_title": label or curve_id,
        "label": label or curve_id,
        "xlabel": "Energy (eV)",
        "x_axis_key": x_axis_key,
        "x_data": [float(v) for v in x],
        "y_data": [float(v) for v in y],
        "is_base": bool(is_base),
        "palette_slot": 0,
    }
    if source_id_override is not None:
        curve["source_id"] = str(source_id_override)
    return curve


class Curve1DEndToEndTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        isolate_runtime()
        app = QApplication.instance()
        cls.app = app if app is not None else QApplication(sys.argv[:1])

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="bandscope-cal-1d-e2e-")
        self.tmp_root = Path(self._tmp.name)
        self.runtime = None
        self._boot()

    def tearDown(self):
        try:
            if self.runtime is not None:
                self.runtime.shutdown()
        except Exception:
            pass
        self.runtime = None
        self._process(3)
        self._tmp.cleanup()

    # ------------------------------------------------------------------ 启动与夹具
    def _process(self, rounds=3):
        app = self.app
        for _ in range(rounds):
            QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
            app.processEvents()

    def _boot(self):
        data_root = self.tmp_root / "data"
        settings = data_root / "settings"
        settings.mkdir(parents=True, exist_ok=True)
        (settings / "builtin.data.json").write_text(
            json.dumps({"derived_root": str(self.tmp_root / "derived")}), encoding="utf-8"
        )
        runtime = KernelRuntime(data_root=data_root)
        receipt = runtime.boot()
        self.runtime = runtime
        self.assertTrue(receipt.ok, receipt.to_dict())
        self.assertIn("builtin.spectral_analysis", receipt.activated)
        self.assertIn("builtin.calibration", receipt.activated)
        self.workspace = runtime.services.lookup(CORE_WORKSPACE)
        self.data = runtime.services.lookup(CORE_DATA)
        self.shell = runtime.services.lookup(CORE_SHELL)
        self.canvas = runtime.services.lookup(CORE_CANVAS)
        self.service = runtime.services.lookup(SERVICE_ID)
        self.assertIsNotNone(self.service)
        self.sa_plugin = runtime.active_instance("builtin.spectral_analysis").plugin
        self.cal_plugin = runtime.active_instance("builtin.calibration").plugin
        self.cal_ctrl = self.cal_plugin.runtime.slice_controller
        self.fixture = write_synthetic_4d(self.tmp_root / "syn4d.npz", shape=(4, 3, 5, 4))
        loaded = self.data.load_source(str(self.fixture["path"]), display_name="合成 4D")
        self.assertTrue(loaded.ok, loaded.message)
        self.source_id = loaded.source_id

    def _source_e_axis(self):
        for axis in self.data.list_axes(self.source_id) or ():
            if str(getattr(axis, "role", "") or "").upper() == "E":
                return axis
        self.fail("来源缺少 E 轴")

    def _source_e(self):
        return np.asarray(self._source_e_axis().values, dtype=np.float64).reshape(-1).copy()

    def _page_params(self, page_id):
        page = self.workspace.get_page(str(page_id))
        provenance = getattr(page, "provenance", None)
        params = provenance.get("params") if isinstance(provenance, dict) else None
        return copy.deepcopy(dict(params or {}))

    def _make_home(self, *, open_view=True):
        receipt = self.workspace.create_page(
            "builtin:home",
            source_id=self.source_id,
            params={"frame_index": 0},
            title="主页",
            open_view=bool(open_view),
            activate=bool(open_view),
        )
        self.assertTrue(receipt.ok, receipt.message)
        self._process()
        return self.workspace.get_page(receipt.page_id), receipt.view_id

    def _add_selection(self, view_id, x_range=(0, 1), y_range=(0, 2), e_range=(1, 3)):
        added = self.shell.execute_command("builtin.crop_selection:add_selection", view_id=view_id)
        self.assertTrue(added.ok and added.result.get("ok"), added)
        selection_id = int(added.result["selection_id"])
        coords = {"X": self.fixture["kx"], "Y": self.fixture["ky"], "E": self.fixture["E"]}
        bounds = []
        for key, indices in zip(("X", "Y", "E"), (x_range, y_range, e_range)):
            values = np.asarray(coords[key], dtype=np.float64)
            low = float(values[int(indices[0])])
            high = float(values[int(indices[1])])
            bounds.extend(sorted((low, high)))
        controller = self.runtime.active_instance(
            "builtin.crop_selection"
        ).plugin._manager.selection_controller
        self.assertTrue(
            controller.update_selection(
                selection_id, CropSelection("3d", ("X", "Y", "E"), tuple(bounds))
            )
        )
        return selection_id

    def _create_edc_single(self):
        home, view_id = self._make_home(open_view=True)
        self._add_selection(view_id, (0, 1), (0, 2), (1, 3))
        receipt = self.sa_plugin.runtime.create_edc(home.page_id, open_view=True, activate=True)
        self.assertTrue(receipt.ok, receipt.message)
        self._process()
        page = self.workspace.get_page(receipt.page_id)
        self.assertEqual(page.page_kind, "builtin:edc_curve")
        return page, receipt.view_id, home

    def _create_edc_comparison(self, *, open_view=False):
        home, view_id = self._make_home(open_view=True)
        self._add_selection(view_id, (0, 1), (0, 2), (1, 3))
        self._add_selection(view_id, (2, 3), (0, 2), (1, 3))
        receipt = self.sa_plugin.runtime.create_edc(
            home.page_id, open_view=bool(open_view), activate=bool(open_view)
        )
        self.assertTrue(receipt.ok, receipt.message)
        self._process()
        page = self.workspace.get_page(receipt.page_id)
        self.assertEqual(page.page_kind, "builtin:curve_comparison_1d")
        return page, receipt.view_id, home

    def _create_energy_dos(self):
        home, _view_id = self._make_home(open_view=False)
        receipt = self.sa_plugin.runtime.create_energy_dos(
            home.page_id, open_view=True, activate=True
        )
        self.assertTrue(receipt.ok, receipt.message)
        self._process()
        page = self.workspace.get_page(receipt.page_id)
        self.assertEqual(page.page_kind, "builtin:energy_dos")
        return page, receipt.view_id, home

    def _create_generic_curve(
        self, x, y, *, source_id=None, open_view=True, label="拟合", x_axis_key="E"
    ):
        base = {
            "curve_kind": "builtin:generic_curve",
            "curve_id": "main",
            "title": label,
            "source_title": label,
            "label": label,
            "xlabel": "E (eV)",
            "x_data": [float(v) for v in x],
            "y_data": [float(v) for v in y],
            "is_base": True,
        }
        if x_axis_key is not None:
            base["x_axis_key"] = str(x_axis_key)
        receipt = self.workspace.create_page(
            "builtin:generic_curve",
            source_id=source_id,
            params={"base_curve": base},
            title="通用曲线",
            open_view=bool(open_view),
            activate=bool(open_view),
        )
        self.assertTrue(receipt.ok, receipt.message)
        self._process()
        return self.workspace.get_page(receipt.page_id), receipt.view_id

    def _create_generic_curves(self, x, labels=("A", "B"), *, source_id=None, open_view=True):
        x_values = [float(v) for v in x]
        series = []
        for index, label in enumerate(labels):
            base_y = float(index + 1) * 2.0
            series.append(
                {
                    "label": str(label),
                    "x_data": list(x_values),
                    "y_data": [base_y + 0.5 * pos for pos in range(len(x_values))],
                }
            )
        params = {
            "curves": {
                "xlabel": "E (eV)",
                "ylabel": "Intensity (a.u.)",
                "series": series,
            }
        }
        receipt = self.workspace.create_page(
            "builtin:generic_curves",
            source_id=source_id,
            params=params,
            title="曲线组",
            open_view=bool(open_view),
            activate=bool(open_view),
        )
        self.assertTrue(receipt.ok, receipt.message)
        self._process()
        return self.workspace.get_page(receipt.page_id), receipt.view_id

    def _create_manual_comparison(
        self, *, policy="shared", x=(0.8, 0.0, -0.8), overlay_sources=(None, None), open_view=True
    ):
        x_values = [float(v) for v in x]
        base = _make_curve("base", x_values, [3.0, 4.0, 5.0], label="基准", is_base=True)
        overlays = []
        for index, source_override in enumerate(overlay_sources):
            overlays.append(
                _make_curve(
                    f"overlay-{index + 1}",
                    x_values,
                    [6.0 + 3.0 * index, 7.0 + 3.0 * index, 8.0 + 3.0 * index],
                    label=f"叠加{index + 1}",
                    source_id_override=source_override,
                )
            )
        params = {
            "comparison_kind": "builtin:edc_curve",
            "x_match_policy": str(policy),
            "base_curve": base,
            "overlay_curves": overlays,
        }
        receipt = self.workspace.create_page(
            "builtin:curve_comparison_1d",
            source_id=self.source_id,
            params=params,
            title="比较",
            open_view=bool(open_view),
            activate=bool(open_view),
        )
        self.assertTrue(receipt.ok, receipt.message)
        self._process()
        return self.workspace.get_page(receipt.page_id), receipt.view_id

    def _create_log_curve(self, comparison_page_id):
        receipt = self.sa_plugin.runtime.apply_log_curve(
            comparison_page_id, open_view=True, activate=True
        )
        self.assertTrue(receipt.ok, receipt.message)
        self._process()
        page = self.workspace.get_page(receipt.page_id)
        self.assertEqual(page.page_kind, "builtin:log_curve")
        return page, receipt.view_id

    # ------------------------------------------------------------------ 视图与真实指针通道
    def _attached(self, view_id):
        attached = self.canvas._attached(str(view_id))
        self.assertIsNotNone(attached)
        return attached

    def _overlay_items(self, view_id):
        attached = self._attached(view_id)
        surface = getattr(attached, "surface", None)
        if surface is not None:
            return list(getattr(surface, "_overlay_items", ()) or ())
        companion = getattr(attached.controller, "controller", None)
        return list(getattr(companion, "_overlay_items", ()) or ())

    def _handles(self, view_id):
        return {
            str(getattr(item, "hit_id", "")): tuple(getattr(item, "data_xy", ()))
            for item in self._overlay_items(view_id)
            if getattr(item, "hit_id", None)
        }

    def _overlay_ids(self, view_id):
        return [
            str(getattr(item, "id", None) or getattr(item, "hit_id", ""))
            for item in self._overlay_items(view_id)
        ]

    def _pointer(self, view_id, page_id, phase, viewport_xy, *, button="left"):
        return PointerEvent2D(
            view_id=str(view_id),
            page_id=str(page_id),
            phase=str(phase),
            button=str(button),
            modifiers=frozenset(),
            viewport_xy=(float(viewport_xy[0]), float(viewport_xy[1])),
            data_xy=None,
            in_axes=False,
            pixel_tolerance_data=(0.0, 0.0),
        )

    def _dispatch_pointer(self, view_id, page_id, phase, viewport_xy, *, button="left"):
        attached = self._attached(view_id)
        event = self._pointer(view_id, page_id, phase, viewport_xy, button=button)
        return attached.controller.dispatch_pointer(event)

    def _handle_viewport(self, view_id, handle_id):
        handles = self._handles(view_id)
        self.assertIn(handle_id, handles)
        x, y = handles[handle_id]
        viewport = self.canvas.map_2d_data_to_viewport(str(view_id), float(x), float(y))
        self.assertIsNotNone(viewport)
        return viewport

    def _activate(self, view_id):
        self.assertTrue(self.cal_ctrl.can_activate_on_focused_view())
        self.assertTrue(self.canvas.activate_tool(str(view_id), TOOL_SLICE_CALIBRATION))
        session = self.cal_ctrl.session
        self.assertIsNotNone(session)
        self.assertEqual(session.view_id, str(view_id))
        self.assertEqual(session.mode, MODE_THREE_LINE)
        self.assertIn(LINE_REF_1, self._overlay_ids(view_id))
        self.assertIn(LINE_REF_2, self._overlay_ids(view_id))
        return session

    def _drag_line_to_display_x(self, view_id, page_id, handle_id, display_x, *, from_body=False):
        """仅传视口坐标，经真实画布通道拖动线身或中点手柄。"""
        session = self.cal_ctrl.session
        self.assertIsNotNone(session)
        start_vp = self._handle_viewport(view_id, handle_id)
        target_y = self._handles(view_id)[handle_id][1]
        if from_body:
            line_id = {HANDLE_L1: LINE_REF_1, HANDLE_L2: LINE_REF_2, HANDLE_ZERO_LINE: LINE_ZERO}[handle_id]
            line = next(item for item in self._overlay_items(view_id) if isinstance(item, Line2D) and item.id == line_id)
            x, y0 = line.start
            y1 = line.end[1]
            body_vp = self.canvas.map_2d_data_to_viewport(view_id, x, y0 + 0.8 * (y1 - y0))
            self.assertIsNotNone(body_vp)
            self.assertGreater(abs(start_vp[1] - body_vp[1]), 10.0)
            start_vp = body_vp
            target_y = y0 + 0.2 * (y1 - y0)
        target_vp = self.canvas.map_2d_data_to_viewport(
            str(view_id), float(display_x), target_y
        )
        self.assertIsNotNone(target_vp)
        action = self._dispatch_pointer(view_id, page_id, "press", start_vp)
        self.assertIs(action, EventAction.CONSUME)
        self.assertEqual(session.drag_target, handle_id)
        action = self._dispatch_pointer(view_id, page_id, "move", target_vp, button="none")
        self.assertIs(action, EventAction.CONSUME)
        action = self._dispatch_pointer(view_id, page_id, "release", target_vp)
        self.assertIs(action, EventAction.CONSUME)
        self.assertIsNone(session.drag_target)
        return target_vp

    def _confirm_spacing(self, distance_text):
        self.cal_ctrl._on_distance_edited(str(distance_text))
        outcome = self.cal_ctrl.confirm_spacing()
        self.assertTrue(outcome.get("ok"), outcome)
        self._process()
        return outcome

    def _confirm_zero(self):
        outcome = self.cal_ctrl.confirm_zero()
        self.assertTrue(outcome.get("ok"), outcome)
        self._process()
        return outcome

    def _has_page_only_notice(self):
        return any(
            str(level) == "warning" and str(message) == CURVE_PAGE_ONLY_NOTICE
            for level, message in self.cal_plugin.runtime.notices
        )

    # ------------------------------------------------------------------ 测试
    def test_service_registered_and_edc_pointer_channel_writes_page_then_source(self):
        entry = self.runtime.services.entry(SERVICE_ID)
        self.assertIsNotNone(entry)
        self.assertEqual(str(getattr(entry, "version", "")), "1.0")
        page, view_id, _home = self._create_edc_single()

        read = self.service.read_curve_axes(page.page_id)
        self.assertTrue(read["ok"], read)
        self.assertEqual(read["page_kind"], "builtin:edc_curve")
        self.assertEqual(read["x_axis_key"], "E")
        self.assertEqual(read["x_unit"], "eV")
        self.assertFalse(read["e_flipped"])
        # 无时间覆盖的 EDC 页是冻结副本（新语义）。
        self.assertFalse(read["recomputable"])
        self.assertFalse(read["curves"][0]["recomputable"])
        self.assertEqual(read["x_match_policy"], "shared")
        self.assertEqual(read["source_id"], self.source_id)
        self.assertEqual(read["curves"][0]["x_data"], [0.8, 0.0, -0.8])
        # 内置 1D 渲染面仍不保存 _snapshot：生产环境走服务回退路径。
        self.assertIsNone(self.canvas.capture_view_snapshot(view_id))

        session = self._activate(view_id)
        ctx = session.context
        self.assertEqual(ctx.plane, "1d")
        self.assertEqual(ctx.h_role, "E")
        self.assertTrue(ctx.h_enabled)
        self.assertFalse(ctx.v_enabled)
        self.assertEqual(ctx.curve_page["origin"], "service")
        self.assertFalse(ctx.curve_page["recomputable"])
        self.assertTrue(ctx.curve_page["base_matches_source"])
        self.assertEqual(ctx.h_range, (1, 3))
        np.testing.assert_allclose(ctx.h_values, self._source_e())
        np.testing.assert_allclose(ctx.h_view_values, np.array([0.8, 0.0, -0.8]))
        self.assertEqual(ctx.source_id, self.source_id)
        self.assertEqual(ctx.h_unit, "eV")

        # 真实指针通道：轴外按压不消费；手柄按压可命中并拖动。
        attached = self._attached(view_id)
        outside = self.canvas.map_2d_viewport_to_data(view_id, 1.0, 1.0)
        self.assertIsNone(outside)
        self.assertIs(
            self._dispatch_pointer(view_id, page.page_id, "press", (1.0, 1.0)),
            EventAction.PASS_THROUGH,
        )
        # 1D 映射（显示数据坐标）往返。
        vp_probe = self.canvas.map_2d_data_to_viewport(view_id, 0.8, 14.4)
        self.assertIsNotNone(vp_probe)
        back_probe = self.canvas.map_2d_viewport_to_data(view_id, *vp_probe)
        self.assertIsNotNone(back_probe)
        self.assertAlmostEqual(float(back_probe[0]), 0.8, places=6)

        # 拖动两条线的线身，分别移到来源序号 1 和 3。
        self._drag_line_to_display_x(view_id, page.page_id, HANDLE_L1, 0.8, from_body=True)
        self._drag_line_to_display_x(view_id, page.page_id, HANDLE_L2, -0.8, from_body=True)
        draft = session.current_line_draft()
        self.assertAlmostEqual(float(draft.l1_src), 1.0, places=6)
        self.assertAlmostEqual(float(draft.l2_src), 3.0, places=6)
        self.assertAlmostEqual(float(draft.distance_text), 1.6, places=6)
        # 两条线的手柄都在纵轴视限的中点。
        mid_y = float(np.mean(attached.surface.ax.get_ylim()))
        handles = self._handles(view_id)
        base = self._page_params(page.page_id)["base_curve"]
        self.assertAlmostEqual(handles[HANDLE_L1][0], 0.8, places=6)
        self.assertAlmostEqual(handles[HANDLE_L1][1], mid_y, places=6)
        self.assertAlmostEqual(handles[HANDLE_L2][0], -0.8, places=6)
        self.assertAlmostEqual(handles[HANDLE_L2][1], mid_y, places=6)

        before_base = copy.deepcopy(base)
        outcome = self._confirm_spacing("1.2")
        self.assertTrue(outcome["ok"], outcome)
        # 冻结副本先写本页再写来源：来源 E 轴更新，本页横轴取新来源 E 轴同一段序号。
        expected_source = np.array([1.2, 0.6, 0.0, -0.6, -1.2])
        expected_segment = expected_source[1:4]
        np.testing.assert_allclose(self._source_e(), expected_source, atol=1e-9)
        after_base = self._page_params(page.page_id)["base_curve"]
        np.testing.assert_allclose(after_base["x_data"], expected_segment, atol=1e-9)
        self.assertEqual(after_base["x_unit"], "eV")
        self.assertEqual(after_base.get("xlabel"), "Energy (eV)")
        self.assertEqual(after_base["y_data"], before_base["y_data"])
        surface = self._attached(view_id).surface
        np.testing.assert_allclose(surface._curve_record["x"], expected_segment, atol=1e-9)
        after_read = self.service.read_curve_axes(page.page_id)
        self.assertTrue(after_read["ok"], after_read)
        self.assertFalse(after_read["recomputable"])
        np.testing.assert_allclose(after_read["curves"][0]["x_data"], expected_segment, atol=1e-9)
        self.assertIsNotNone(self.cal_ctrl.session)
        self.assertEqual(self.cal_ctrl.session.mode, MODE_THREE_LINE)
        self.assertIsNotNone(attached)

    def test_edc_recomputable_with_time_override_writes_source_only_and_follows_source(self):
        page, view_id, _home = self._create_edc_single()
        provider = self.sa_plugin.provider("builtin:edc_curve")
        binding = provider.interval_binding(
            self.workspace.get_page(page.page_id),
            self.data.list_axes(self.source_id),
            kind=INTERVAL_KIND_TIME,
        )
        self.assertIsNotNone(binding)
        interval = AxisInterval(
            binding.space.minimum,
            binding.space.maximum,
            low=10.0,
            up=60.0,
            locked=False,
            axis_key="delay",
        )
        written = binding.write(interval)
        self.assertIn("time_interval", written)
        update = self.workspace.update_page_params(page.page_id, written, recompute=True)
        self.assertTrue(update.ok, update.message)
        self._process()
        read = self.service.read_curve_axes(page.page_id)
        self.assertTrue(read["ok"], read)
        self.assertTrue(read["recomputable"])
        self.assertTrue(read["curves"][0]["recomputable"])
        np.testing.assert_allclose(read["curves"][0]["x_data"], [0.8, 0.0, -0.8], atol=1e-9)
        before_base = copy.deepcopy(self._page_params(page.page_id)["base_curve"])

        session = self._activate(view_id)
        ctx = session.context
        self.assertTrue(ctx.curve_page["recomputable"])
        self.assertTrue(ctx.curve_page["base_matches_source"])
        self.assertEqual(ctx.h_range, (1, 3))
        self._drag_line_to_display_x(view_id, page.page_id, HANDLE_L1, 0.8)
        self._drag_line_to_display_x(view_id, page.page_id, HANDLE_L2, -0.8)
        self.assertAlmostEqual(
            float(session.current_line_draft().distance_text), 1.6, places=6
        )
        outcome = self._confirm_spacing("1.2")
        self.assertTrue(outcome["ok"], outcome)
        expected_source = np.array([1.2, 0.6, 0.0, -0.6, -1.2])
        expected_segment = np.array([0.6, 0.0, -0.6])
        np.testing.assert_allclose(self._source_e(), expected_source, atol=1e-9)
        # 可重算页只写来源：页面冻结参数不变。
        after_base = self._page_params(page.page_id)["base_curve"]
        self.assertEqual(after_base["x_data"], before_base["x_data"])
        self.assertEqual(after_base["y_data"], before_base["y_data"])
        # 带时间覆盖的重算页在来源定标后跟随新的来源 E 轴。
        after_read = self.service.read_curve_axes(page.page_id)
        self.assertTrue(after_read["ok"], after_read)
        self.assertTrue(after_read["recomputable"])
        np.testing.assert_allclose(
            after_read["curves"][0]["x_data"], expected_segment, atol=1e-9
        )
        provider_context = provider._build_context(
            self.workspace.get_page(page.page_id), self.sa_plugin.runtime._data, None
        )
        np.testing.assert_allclose(
            np.asarray(provider_context["x_data"], dtype=np.float64),
            expected_segment,
            atol=1e-9,
        )
        surface = self._attached(view_id).surface
        np.testing.assert_allclose(surface._curve_record["x"], expected_segment, atol=1e-9)

    def test_energy_dos_frozen_e_flipped_spacing_and_zero_sync_page_and_source(self):
        page, view_id, _home = self._create_energy_dos()
        update = self.workspace.update_page_params(
            page.page_id, {"source_page_id": "missing-page", "e_flipped": True}, recompute=True
        )
        self.assertTrue(update.ok, update.message)
        self._process()
        source_before = self._source_e()
        read = self.service.read_curve_axes(page.page_id)
        self.assertTrue(read["ok"], read)
        self.assertFalse(read["recomputable"])
        self.assertTrue(read["e_flipped"])
        self.assertEqual(read["source_id"], self.source_id)
        np.testing.assert_allclose(read["curves"][0]["x_data"], source_before)
        surface = self._attached(view_id).surface
        self.assertIsNotNone(surface._mapper)
        np.testing.assert_allclose(surface._curve_record["x"], _mirror(source_before))

        session = self._activate(view_id)
        ctx = session.context
        self.assertTrue(ctx.e_flipped)
        self.assertEqual(ctx.h_range, (0, 4))
        np.testing.assert_allclose(ctx.h_values, source_before)
        display = _mirror(source_before)  # [-1.6,-0.8,0,0.8,1.6]
        np.testing.assert_allclose(ctx.h_view_values, display)
        self.assertTrue(ctx.curve_page["base_matches_source"])
        y_mid = 0.5 * (
            ctx.display_bounds()[2] + ctx.display_bounds()[3]
        )
        vp = self.canvas.map_2d_data_to_viewport(view_id, -0.8, y_mid)
        self.assertIsNotNone(vp)
        roundtrip = self.canvas.map_2d_viewport_to_data(view_id, *vp)
        self.assertIsNotNone(roundtrip)
        self.assertAlmostEqual(float(roundtrip[0]), -0.8, places=6)

        # 显示空间镜像：拖到显示 -0.8（来源序号 1）与显示 0.8（来源序号 3）。
        self._drag_line_to_display_x(view_id, page.page_id, HANDLE_L1, -0.8)
        self._drag_line_to_display_x(view_id, page.page_id, HANDLE_L2, 0.8)
        draft = session.current_line_draft()
        self.assertAlmostEqual(float(draft.l1_src), 1.0, places=6)
        self.assertAlmostEqual(float(draft.l2_src), 3.0, places=6)
        self.assertAlmostEqual(float(draft.distance_text), 1.6, places=6)
        outcome = self._confirm_spacing("1.2")
        self.assertTrue(outcome["ok"], outcome)
        expected = np.array([1.2, 0.6, 0.0, -0.6, -1.2])
        np.testing.assert_allclose(self._source_e(), expected, atol=1e-9)
        page_base = self._page_params(page.page_id)["base_curve"]
        np.testing.assert_allclose(page_base["x_data"], expected, atol=1e-9)
        self.assertEqual(page_base.get("x_unit"), "eV")
        self.assertEqual(self._page_params(page.page_id).get("e_flipped"), True)
        self.assertIsNotNone(self.cal_ctrl.session)
        surface = self._attached(view_id).surface
        np.testing.assert_allclose(surface._curve_record["x"], _mirror(expected), atol=1e-9)

        # 零点：在 E 翻转显示下拖到来源序号 3（物理 -0.6，显示 0.6）。
        ctx_after = self.cal_ctrl.session.context
        zero_display = float(ctx_after.source_index_to_display_data(3.0, 0.5)[0])
        self.assertAlmostEqual(zero_display, 0.6, places=6)
        self._drag_line_to_display_x(view_id, page.page_id, HANDLE_ZERO_LINE, zero_display)
        self.assertAlmostEqual(
            float(self.cal_ctrl.session.current_line_draft().zero_src), 3.0, places=6
        )
        zero_outcome = self._confirm_zero()
        self.assertTrue(zero_outcome["ok"], zero_outcome)
        shifted = np.array([1.8, 1.2, 0.6, 0.0, -0.6])
        np.testing.assert_allclose(self._source_e(), shifted, atol=1e-9)
        page_base = self._page_params(page.page_id)["base_curve"]
        np.testing.assert_allclose(page_base["x_data"], shifted, atol=1e-9)
        self.assertAlmostEqual(float(page_base["x_data"][3]), 0.0, places=9)
        surface = self._attached(view_id).surface
        np.testing.assert_allclose(surface._curve_record["x"], _mirror(shifted), atol=1e-9)

    def test_zero_line_reset_restores_last_confirmation_and_leaves_spacing_untouched(self):
        page, view_id = self._create_generic_curve([0, 1, 2, 3, 4], [1, 3, 2, 1, 8])
        session = self._activate(view_id)
        draft = session.current_line_draft()
        self.cal_ctrl._on_distance_edited("2.5")
        self._drag_line_to_display_x(view_id, page.page_id, HANDLE_ZERO_LINE, 2.0, from_body=True)
        self.assertAlmostEqual(draft.zero_src, 2.0)
        popup = self.cal_ctrl.zero_popup
        popup.reset_button.click()
        self._process()
        self.assertFalse(popup.isVisible())
        self.assertAlmostEqual(draft.zero_src, 0.0)
        self.assertEqual(draft.distance_text, "2.5")
        self.assertAlmostEqual(self._handles(view_id)[HANDLE_ZERO_LINE][0], 0.0)
        self._drag_line_to_display_x(view_id, page.page_id, HANDLE_ZERO_LINE, 1.5, from_body=True)
        self.assertTrue(popup.isVisible())
        self._confirm_zero()
        self._drag_line_to_display_x(view_id, page.page_id, HANDLE_ZERO_LINE, 1.0, from_body=True)
        popup.reset_button.click()
        self.assertAlmostEqual(draft.zero_src, 1.5)
        self.assertAlmostEqual(self._handles(view_id)[HANDLE_ZERO_LINE][0], 0.0)

    def test_generic_curve_no_source_only_page_with_notice(self):
        # 未声明 x_axis_key：横轴角色由标签 E (eV) 解析为 E，且不镜像。
        page, view_id = self._create_generic_curve(
            [-1.0, 0.0, 1.0], [1.0, 2.0, 3.0], x_axis_key=None
        )
        read = self.service.read_curve_axes(page.page_id)
        self.assertTrue(read["ok"], read)
        self.assertEqual(read["page_kind"], "builtin:generic_curve")
        self.assertEqual(read["x_axis_key"], "E")
        self.assertEqual(read["x_unit"], "eV")
        self.assertFalse(read["e_flipped"])
        self.assertFalse(read["recomputable"])
        self.assertIsNone(read["source_id"])
        self.assertEqual(read["curves"][0]["x_data"], [-1.0, 0.0, 1.0])

        session = self._activate(view_id)
        ctx = session.context
        self.assertEqual(ctx.source_id, "")
        self.assertFalse(ctx.e_flipped)
        self.assertFalse(ctx.curve_page["base_matches_source"])
        self.assertEqual(ctx.h_range, (0, 2))
        np.testing.assert_allclose(ctx.h_values, np.array([-1.0, 0.0, 1.0]))
        np.testing.assert_allclose(ctx.h_view_values, np.array([-1.0, 0.0, 1.0]))

        self._drag_line_to_display_x(view_id, page.page_id, HANDLE_L1, -1.0)
        self._drag_line_to_display_x(view_id, page.page_id, HANDLE_L2, 1.0)
        draft = session.current_line_draft()
        self.assertAlmostEqual(float(draft.l1_src), 0.0, places=6)
        self.assertAlmostEqual(float(draft.l2_src), 2.0, places=6)
        self.assertAlmostEqual(float(draft.distance_text), 2.0, places=6)
        outcome = self._confirm_spacing("4.0")
        self.assertTrue(outcome["ok"], outcome)
        self.assertTrue(self._has_page_only_notice())
        expected = np.array([-2.0, 0.0, 2.0])
        page_base = self._page_params(page.page_id)["base_curve"]
        np.testing.assert_allclose(page_base["x_data"], expected, atol=1e-9)
        self.assertEqual(page_base.get("x_unit"), "eV")
        self.assertEqual(page_base["y_data"], [1.0, 2.0, 3.0])
        np.testing.assert_allclose(
            self.service.read_curve_axes(page.page_id)["curves"][0]["x_data"], expected
        )
        surface = self._attached(view_id).surface
        np.testing.assert_allclose(surface._curve_record["x"], expected, atol=1e-9)

        # 零点：拖到显示 2（样本序号 2），确认后该样本为 0。
        self.assertIsNotNone(self.cal_ctrl.session)
        self._drag_line_to_display_x(view_id, page.page_id, HANDLE_ZERO_LINE, 2.0, from_body=True)
        self._confirm_zero()
        shifted = np.array([-4.0, -2.0, 0.0])
        page_base = self._page_params(page.page_id)["base_curve"]
        np.testing.assert_allclose(page_base["x_data"], shifted, atol=1e-9)
        np.testing.assert_allclose(
            self.service.read_curve_axes(page.page_id)["curves"][0]["x_data"], shifted
        )

    def test_generic_curve_with_nonmatching_source_only_page_source_unchanged(self):
        source_before = self._source_e()
        page, view_id = self._create_generic_curve(
            [-1.0, 0.0, 1.0], [1.0, 2.0, 3.0], source_id=self.source_id
        )
        read = self.service.read_curve_axes(page.page_id)
        self.assertTrue(read["ok"], read)
        self.assertFalse(read["recomputable"])
        self.assertEqual(read["source_id"], self.source_id)

        session = self._activate(view_id)
        ctx = session.context
        self.assertEqual(ctx.source_id, self.source_id)
        self.assertFalse(ctx.curve_page["base_matches_source"])
        self.assertEqual(ctx.h_range, (0, 2))
        np.testing.assert_allclose(ctx.h_values, np.array([-1.0, 0.0, 1.0]))

        self._drag_line_to_display_x(view_id, page.page_id, HANDLE_L1, -1.0)
        self._drag_line_to_display_x(view_id, page.page_id, HANDLE_L2, 1.0)
        outcome = self._confirm_spacing("4.0")
        self.assertTrue(outcome["ok"], outcome)
        self.assertTrue(self._has_page_only_notice())
        expected = np.array([-2.0, 0.0, 2.0])
        np.testing.assert_allclose(self._page_params(page.page_id)["base_curve"]["x_data"], expected, atol=1e-9)
        np.testing.assert_allclose(self._source_e(), source_before, atol=1e-12)

    def test_curve_comparison_per_curve_real_service_syncs_base_only_and_root_source(self):
        page, view_id, _home = self._create_edc_comparison(open_view=True)
        read = self.service.read_curve_axes(page.page_id)
        self.assertTrue(read["ok"], read)
        self.assertEqual(read["page_kind"], "builtin:curve_comparison_1d")
        self.assertEqual(read["view"], "curves")
        self.assertEqual(read["x_axis_key"], "E")
        self.assertEqual(read["x_unit"], "eV")
        self.assertEqual(read["x_match_policy"], "per_curve")
        self.assertFalse(read["recomputable"])
        self.assertEqual(read["source_id"], self.source_id)
        self.assertEqual(len(read["curves"]), 2)
        for curve in read["curves"]:
            self.assertEqual(curve["x_data"], [0.8, 0.0, -0.8])
        before_params = self._page_params(page.page_id)
        before_base_y = before_params["base_curve"]["y_data"]
        before_overlay_x = before_params["overlay_curves"][0]["x_data"]
        before_overlay_y = before_params["overlay_curves"][0]["y_data"]

        session = self._activate(view_id)
        ctx = session.context
        self.assertEqual(ctx.h_range, (1, 3))
        self.assertTrue(ctx.curve_page["base_matches_source"])
        self.assertEqual(ctx.curve_page["x_match_policy"], "per_curve")
        self._drag_line_to_display_x(view_id, page.page_id, HANDLE_L1, 0.8)
        self._drag_line_to_display_x(view_id, page.page_id, HANDLE_L2, -0.8)
        self.assertAlmostEqual(
            float(session.current_line_draft().distance_text), 1.6, places=6
        )
        outcome = self._confirm_spacing("1.2")
        self.assertTrue(outcome["ok"], outcome)
        expected_source = np.array([1.2, 0.6, 0.0, -0.6, -1.2])
        expected_segment = np.array([0.6, 0.0, -0.6])
        np.testing.assert_allclose(self._source_e(), expected_source, atol=1e-9)
        after_params = self._page_params(page.page_id)
        np.testing.assert_allclose(after_params["base_curve"]["x_data"], expected_segment, atol=1e-9)
        self.assertEqual(after_params["base_curve"]["x_unit"], "eV")
        self.assertEqual(after_params["base_curve"]["y_data"], before_base_y)
        # per_curve：叠加曲线（即便同源同批采样）保持不动。
        self.assertEqual(after_params["overlay_curves"][0]["x_data"], before_overlay_x)
        self.assertEqual(after_params["overlay_curves"][0]["y_data"], before_overlay_y)
        after_read = self.service.read_curve_axes(page.page_id)
        np.testing.assert_allclose(
            after_read["curves"][0]["x_data"], expected_segment, atol=1e-9
        )
        self.assertEqual(after_read["curves"][1]["x_data"], before_overlay_x)

    def test_curve_comparison_shared_real_service_syncs_whole_page_and_root_source(self):
        page, view_id = self._create_manual_comparison(
            policy="shared", overlay_sources=(None, "other-src")
        )
        read = self.service.read_curve_axes(page.page_id)
        self.assertTrue(read["ok"], read)
        self.assertEqual(read["page_kind"], "builtin:curve_comparison_1d")
        self.assertEqual(read["x_match_policy"], "shared")
        self.assertFalse(read["recomputable"])
        self.assertEqual(read["source_id"], self.source_id)
        self.assertEqual(
            [curve["curve_id"] for curve in read["curves"]], ["base", "overlay-1", "overlay-2"]
        )
        self.assertEqual(read["curves"][2]["source_id"], "other-src")
        before_params = self._page_params(page.page_id)
        before_ys = [
            before_params["base_curve"]["y_data"],
            before_params["overlay_curves"][0]["y_data"],
            before_params["overlay_curves"][1]["y_data"],
        ]

        session = self._activate(view_id)
        ctx = session.context
        self.assertEqual(ctx.h_range, (1, 3))
        ranges = {curve["curve_id"]: curve["matched_range"] for curve in ctx.curve_page["curves"]}
        self.assertEqual(
            ranges, {"base": (1, 3), "overlay-1": (1, 3), "overlay-2": (1, 3)}
        )
        self._drag_line_to_display_x(view_id, page.page_id, HANDLE_L1, 0.8)
        self._drag_line_to_display_x(view_id, page.page_id, HANDLE_L2, -0.8)
        outcome = self._confirm_spacing("1.2")
        self.assertTrue(outcome["ok"], outcome)
        expected_source = np.array([1.2, 0.6, 0.0, -0.6, -1.2])
        expected_segment = np.array([0.6, 0.0, -0.6])
        np.testing.assert_allclose(self._source_e(), expected_source, atol=1e-9)
        after_params = self._page_params(page.page_id)
        self.assertEqual(after_params["base_curve"]["x_unit"], "eV")
        np.testing.assert_allclose(after_params["base_curve"]["x_data"], expected_segment, atol=1e-9)
        self.assertEqual(after_params["base_curve"]["y_data"], before_ys[0])
        for index in range(2):
            overlay = after_params["overlay_curves"][index]
            self.assertEqual(overlay["x_unit"], "eV")
            np.testing.assert_allclose(overlay["x_data"], expected_segment, atol=1e-9)
            self.assertEqual(overlay["y_data"], before_ys[index + 1])
        # 仅根数据源被写回；other-src 曲线只随 shared 整页横轴同步。
        after_read = self.service.read_curve_axes(page.page_id)
        for curve in after_read["curves"]:
            np.testing.assert_allclose(curve["x_data"], expected_segment, atol=1e-9)
        self.assertEqual(after_read["curves"][2]["source_id"], "other-src")
        self.assertEqual(after_read["source_id"], self.source_id)

    def test_log_curve_real_service_per_curve_syncs_base_only_and_root_source(self):
        comparison, _cmp_view, _home = self._create_edc_comparison(open_view=False)
        page, view_id = self._create_log_curve(comparison.page_id)
        read = self.service.read_curve_axes(page.page_id)
        self.assertTrue(read["ok"], read)
        self.assertEqual(read["page_kind"], "builtin:log_curve")
        self.assertEqual(read["view"], "curves")
        self.assertEqual(read["x_axis_key"], "E")
        self.assertEqual(read["x_unit"], "eV")
        self.assertEqual(read["x_match_policy"], "per_curve")
        self.assertFalse(read["recomputable"])
        self.assertEqual(read["source_id"], self.source_id)
        self.assertEqual(len(read["curves"]), 2)
        for curve in read["curves"]:
            self.assertEqual(curve["x_data"], [0.8, 0.0, -0.8])
        before_params = self._page_params(page.page_id)
        before_base_y = before_params["base_curve"]["y_data"]
        before_overlay_x = before_params["overlay_curves"][0]["x_data"]
        before_overlay_y = before_params["overlay_curves"][0]["y_data"]

        session = self._activate(view_id)
        self.assertEqual(session.context.h_range, (1, 3))
        self._drag_line_to_display_x(view_id, page.page_id, HANDLE_L1, 0.8)
        self._drag_line_to_display_x(view_id, page.page_id, HANDLE_L2, -0.8)
        outcome = self._confirm_spacing("1.2")
        self.assertTrue(outcome["ok"], outcome)
        expected_source = np.array([1.2, 0.6, 0.0, -0.6, -1.2])
        expected_segment = np.array([0.6, 0.0, -0.6])
        np.testing.assert_allclose(self._source_e(), expected_source, atol=1e-9)
        after_params = self._page_params(page.page_id)
        np.testing.assert_allclose(after_params["base_curve"]["x_data"], expected_segment, atol=1e-9)
        self.assertEqual(after_params["base_curve"]["x_unit"], "eV")
        self.assertEqual(after_params["base_curve"]["y_data"], before_base_y)
        self.assertEqual(after_params["overlay_curves"][0]["x_data"], before_overlay_x)
        self.assertEqual(after_params["overlay_curves"][0]["y_data"], before_overlay_y)
        after_read = self.service.read_curve_axes(page.page_id)
        np.testing.assert_allclose(
            after_read["curves"][0]["x_data"], expected_segment, atol=1e-9
        )
        self.assertEqual(after_read["curves"][1]["x_data"], before_overlay_x)

    def test_generic_curves_real_service_shared_syncs_page_and_root_source(self):
        page, view_id = self._create_generic_curves(
            [0.8, 0.0, -0.8], labels=("A", "B"), source_id=self.source_id
        )
        read = self.service.read_curve_axes(page.page_id)
        self.assertTrue(read["ok"], read)
        self.assertEqual(read["page_kind"], "builtin:generic_curves")
        self.assertEqual(read["view"], "curves")
        self.assertEqual(read["x_axis_key"], "E")
        self.assertEqual(read["x_unit"], "eV")
        self.assertFalse(read["e_flipped"])
        self.assertEqual(read["x_match_policy"], "shared")
        self.assertFalse(read["recomputable"])
        self.assertEqual(read["source_id"], self.source_id)
        self.assertEqual(read["base_curve_id"], "plugin:1")
        self.assertEqual(
            [curve["curve_id"] for curve in read["curves"]], ["plugin:1", "plugin:2"]
        )
        before_params = self._page_params(page.page_id)
        before_ys = [item["y_data"] for item in before_params["curves"]["series"]]

        session = self._activate(view_id)
        ctx = session.context
        self.assertEqual(ctx.h_range, (1, 3))
        self.assertFalse(ctx.e_flipped)
        np.testing.assert_allclose(ctx.h_view_values, np.array([0.8, 0.0, -0.8]))
        self._drag_line_to_display_x(view_id, page.page_id, HANDLE_L1, 0.8)
        self._drag_line_to_display_x(view_id, page.page_id, HANDLE_L2, -0.8)
        outcome = self._confirm_spacing("1.2")
        self.assertTrue(outcome["ok"], outcome)
        expected_source = np.array([1.2, 0.6, 0.0, -0.6, -1.2])
        expected_segment = np.array([0.6, 0.0, -0.6])
        np.testing.assert_allclose(self._source_e(), expected_source, atol=1e-9)
        after_params = self._page_params(page.page_id)
        spec = after_params["curves"]
        self.assertEqual(spec["x_unit"], "eV")
        for index, item in enumerate(spec["series"]):
            np.testing.assert_allclose(item["x_data"], expected_segment, atol=1e-9)
            self.assertEqual(item["y_data"], before_ys[index])
        after_read = self.service.read_curve_axes(page.page_id)
        for curve in after_read["curves"]:
            np.testing.assert_allclose(curve["x_data"], expected_segment, atol=1e-9)

        # 零点：拖到显示 -0.6（来源序号 3），确认后整页 series 与根来源同步平移。
        self.assertIsNotNone(self.cal_ctrl.session)
        self._drag_line_to_display_x(view_id, page.page_id, HANDLE_ZERO_LINE, -0.6)
        self._confirm_zero()
        shifted_source = np.array([1.8, 1.2, 0.6, 0.0, -0.6])
        shifted_segment = shifted_source[1:4]
        np.testing.assert_allclose(self._source_e(), shifted_source, atol=1e-9)
        after_zero = self._page_params(page.page_id)["curves"]
        self.assertEqual(after_zero["x_unit"], "eV")
        for index, item in enumerate(after_zero["series"]):
            np.testing.assert_allclose(item["x_data"], shifted_segment, atol=1e-9)
            self.assertEqual(item["y_data"], before_ys[index])
        zero_read = self.service.read_curve_axes(page.page_id)
        for curve in zero_read["curves"]:
            np.testing.assert_allclose(curve["x_data"], shifted_segment, atol=1e-9)

    def test_collection_lines_span_visible_axes_and_preserve_drafts_on_zoom(self):
        page, view_id = self._create_generic_curves([-2, -1, 0, 1, 2])
        axes = self._attached(view_id).controller.controller._axes
        self.assertTrue(self.canvas.set_curve_zoom_ratio(view_id, 4.0, 2.0))
        session = self._activate(view_id)
        draft = session.current_line_draft()
        self.cal_ctrl._on_distance_edited("3.5")
        before = (draft.l1_src, draft.l2_src, draft.zero_src)

        def check_lines():
            lines = {item.id: item for item in self._overlay_items(view_id) if isinstance(item, Line2D)}
            self.assertEqual(set(lines), {LINE_REF_1, LINE_REF_2, LINE_ZERO})
            x0, x1 = axes.get_xlim()
            for line in lines.values():
                self.assertLess(x0, line.start[0])
                self.assertLess(line.start[0], x1)
                self.assertEqual(line.start[0], line.end[0])
                np.testing.assert_allclose([line.start[1], line.end[1]], axes.get_ylim())

        check_lines()
        self.assertTrue(self.canvas.reset_curve_zoom(view_id))
        self._process()
        check_lines()
        self.assertEqual(before, (draft.l1_src, draft.l2_src, draft.zero_src))
        self.assertEqual(draft.distance_text, "3.5")
        self._drag_line_to_display_x(view_id, page.page_id, HANDLE_L1, -1.5, from_body=True)
        self.assertAlmostEqual(draft.l1_src, 0.5)

    def test_generic_curves_no_source_only_page_with_notice(self):
        page, view_id = self._create_generic_curves([0.0, 1.0, 2.0], labels=("A", "B"))
        read = self.service.read_curve_axes(page.page_id)
        self.assertTrue(read["ok"], read)
        self.assertEqual(read["page_kind"], "builtin:generic_curves")
        self.assertEqual(read["x_axis_key"], "E")
        self.assertEqual(read["x_unit"], "eV")
        self.assertFalse(read["e_flipped"])
        self.assertEqual(read["x_match_policy"], "shared")
        self.assertFalse(read["recomputable"])
        self.assertIsNone(read["source_id"])
        before_ys = [item["y_data"] for item in self._page_params(page.page_id)["curves"]["series"]]

        session = self._activate(view_id)
        ctx = session.context
        self.assertEqual(ctx.source_id, "")
        self.assertFalse(ctx.e_flipped)
        self.assertFalse(ctx.curve_page["base_matches_source"])
        self.assertEqual(ctx.h_range, (0, 2))
        np.testing.assert_allclose(ctx.h_view_values, np.array([0.0, 1.0, 2.0]))
        self._drag_line_to_display_x(view_id, page.page_id, HANDLE_L1, 0.0)
        self._drag_line_to_display_x(view_id, page.page_id, HANDLE_L2, 2.0)
        outcome = self._confirm_spacing("6.0")
        self.assertTrue(outcome["ok"], outcome)
        self.assertTrue(self._has_page_only_notice())
        expected = np.array([0.0, 3.0, 6.0])
        for index, item in enumerate(self._page_params(page.page_id)["curves"]["series"]):
            np.testing.assert_allclose(item["x_data"], expected, atol=1e-9)
            self.assertEqual(item["y_data"], before_ys[index])
        after_read = self.service.read_curve_axes(page.page_id)
        for curve in after_read["curves"]:
            np.testing.assert_allclose(curve["x_data"], expected, atol=1e-9)

        # 零点：仅改本页并提示。
        self.assertIsNotNone(self.cal_ctrl.session)
        self._drag_line_to_display_x(view_id, page.page_id, HANDLE_ZERO_LINE, 6.0, from_body=True)
        self._confirm_zero()
        shifted = np.array([-6.0, -3.0, 0.0])
        for index, item in enumerate(self._page_params(page.page_id)["curves"]["series"]):
            np.testing.assert_allclose(item["x_data"], shifted, atol=1e-9)
            self.assertEqual(item["y_data"], before_ys[index])
        zero_read = self.service.read_curve_axes(page.page_id)
        for curve in zero_read["curves"]:
            np.testing.assert_allclose(curve["x_data"], shifted, atol=1e-9)

    def test_comparison_recomputable_with_time_override_writes_source_only(self):
        page, view_id, _home = self._create_edc_comparison(open_view=True)
        provider = self.sa_plugin.provider("builtin:curve_comparison_1d")
        binding = provider.interval_binding(
            self.workspace.get_page(page.page_id),
            self.data.list_axes(self.source_id),
            kind=INTERVAL_KIND_TIME,
        )
        self.assertIsNotNone(binding)
        interval = AxisInterval(
            binding.space.minimum,
            binding.space.maximum,
            low=10.0,
            up=60.0,
            locked=False,
            axis_key="delay",
        )
        written = binding.write(interval)
        update = self.workspace.update_page_params(page.page_id, written, recompute=True)
        self.assertTrue(update.ok, update.message)
        self._process()
        read = self.service.read_curve_axes(page.page_id)
        self.assertTrue(read["ok"], read)
        self.assertTrue(read["recomputable"])
        self.assertTrue(all(curve["recomputable"] for curve in read["curves"]))
        before_params = self._page_params(page.page_id)
        before_base_x = before_params["base_curve"]["x_data"]
        before_overlay_x = before_params["overlay_curves"][0]["x_data"]

        session = self._activate(view_id)
        ctx = session.context
        self.assertTrue(ctx.curve_page["recomputable"])
        self.assertTrue(ctx.curve_page["base_matches_source"])
        self.assertEqual(ctx.h_range, (1, 3))
        self._drag_line_to_display_x(view_id, page.page_id, HANDLE_L1, 0.8)
        self._drag_line_to_display_x(view_id, page.page_id, HANDLE_L2, -0.8)
        outcome = self._confirm_spacing("1.2")
        self.assertTrue(outcome["ok"], outcome)
        expected_source = np.array([1.2, 0.6, 0.0, -0.6, -1.2])
        np.testing.assert_allclose(self._source_e(), expected_source, atol=1e-9)
        # 可重算页只提交来源，持久化页面曲线参数不变。
        after_params = self._page_params(page.page_id)
        self.assertEqual(after_params["base_curve"]["x_data"], before_base_x)
        self.assertEqual(after_params["overlay_curves"][0]["x_data"], before_overlay_x)
        # 带时间覆盖的比较页在来源定标后跟随新的来源 E 轴（read_curve_axes 与提供者上下文）。
        expected_segment = np.array([0.6, 0.0, -0.6])
        after_read = self.service.read_curve_axes(page.page_id)
        self.assertTrue(after_read["ok"], after_read)
        self.assertTrue(after_read["recomputable"])
        for curve in after_read["curves"]:
            np.testing.assert_allclose(curve["x_data"], expected_segment, atol=1e-9)
        provider_context = provider.compute_context(
            self.workspace.get_page(page.page_id), self.sa_plugin.runtime._data
        )
        context_curves = list(provider_context.get("curves") or ())
        self.assertEqual(len(context_curves), 2)
        for curve in context_curves:
            np.testing.assert_allclose(
                np.asarray(curve.get("x_data"), dtype=np.float64),
                expected_segment,
                atol=1e-9,
            )

    def test_unit_contract_updates_xlabel_and_curve_unit(self):
        page, view_id, _home = self._create_edc_single()
        read = self.service.read_curve_axes(page.page_id)
        self.assertTrue(read["ok"], read)
        self.assertEqual(read["x_unit"], "eV")
        self.assertFalse(read["recomputable"])
        session = self._activate(view_id)
        self._drag_line_to_display_x(view_id, page.page_id, HANDLE_L1, 0.8)
        self._drag_line_to_display_x(view_id, page.page_id, HANDLE_L2, -0.8)
        self.assertAlmostEqual(
            float(session.current_line_draft().distance_text), 1.6, places=6
        )
        # 确认间距时把间距单位改成 meV。
        self.cal_ctrl._on_unit_edited("meV")
        outcome = self._confirm_spacing("1.2")
        self.assertTrue(outcome["ok"], outcome)
        expected_source = np.array([1.2, 0.6, 0.0, -0.6, -1.2])
        expected_segment = expected_source[1:4]
        np.testing.assert_allclose(self._source_e(), expected_source, atol=1e-9)
        self.assertEqual(str(getattr(self._source_e_axis(), "unit", "") or ""), "meV")
        base = self._page_params(page.page_id)["base_curve"]
        np.testing.assert_allclose(base["x_data"], expected_segment, atol=1e-9)
        self.assertEqual(base.get("x_unit"), "meV")
        self.assertEqual(base.get("xlabel"), "Energy (meV)")
        after_read = self.service.read_curve_axes(page.page_id)
        self.assertTrue(after_read["ok"], after_read)
        self.assertEqual(after_read["x_unit"], "meV")
        np.testing.assert_allclose(
            after_read["curves"][0]["x_data"], expected_segment, atol=1e-9
        )
        surface = self._attached(view_id).surface
        self.assertIn("meV", str(surface._curve_record.get("x_label") or ""))

    def test_slice_dos_non_energy_page_rejected_by_real_service(self):
        home, view_id = self._make_home(open_view=True)
        self._add_selection(view_id, (0, 1), (0, 2), (1, 3))
        receipt = self.sa_plugin.runtime.create_slice_dos(home.page_id, open_view=True, activate=True)
        self.assertTrue(receipt.ok, receipt.message)
        self._process()
        page = self.workspace.get_page(receipt.page_id)
        self.assertEqual(page.page_kind, "builtin:slice_dos")
        read = self.service.read_curve_axes(page.page_id)
        self.assertTrue(read["ok"], read)
        self.assertEqual(read["x_axis_key"], "delay")
        self.assertFalse(self.cal_ctrl.can_activate_on_focused_view())
        self.assertFalse(self.canvas.activate_tool(receipt.view_id, TOOL_SLICE_CALIBRATION))
        self.assertIsNone(self.cal_ctrl.session)


if __name__ == "__main__":
    unittest.main()
