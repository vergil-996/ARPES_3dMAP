# -*- coding: utf-8 -*-
"""Offline acceptance matrix S1-S9 for Phase 2A (evidence summary, calibration, review & delivery)."""
from __future__ import annotations

import itertools
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from dataclasses import replace

import numpy as np

from bandscope.builtin.agent import operations, plot
from bandscope.builtin.agent.controller import ChatController
from bandscope.builtin.agent.mcp import McpSession
from bandscope.builtin.agent.recovery import measurement_receipt
from bandscope.builtin.agent.runtime import AgentRuntime, _snapshot_brief
from bandscope.builtin.agent.task_state import Criterion, PASSED, PENDING, TaskRecord
from bandscope.builtin.agent.tools import Rejected
from bandscope.contracts.agent import AuthorizationLevel
from bandscope.contracts.data import AxisSpec, DataKind, DataScope, DataSnapshot, ScanAxisSpec
from tests.support.agent_science import pair


class _FakeCtx:
    def __init__(self, data_dir: Path) -> None:
        self.plugin_id = "builtin.agent"
        self.data_dir = data_dir

    def settings_store(self):
        return None

    def contributions(self, _ext_id: str):
        return ()

    def publish(self, *_args, **_kwargs):
        return None


class _FakeWorkspace:
    def __init__(self, pages: dict, sources: list) -> None:
        self._pages = dict(pages)
        self._sources = list(sources)
        self.active_page_id = next(iter(pages)) if pages else ""
        self.created_pages: list = []

    def list_sources(self):
        return list(self._sources)

    def list_pages(self, source_id: str):
        return [p for p in self._pages.values() if p.source_id == source_id]

    def get_page(self, page_id: str):
        return self._pages.get(str(page_id))

    def active_page(self):
        return self._pages.get(self.active_page_id)

    def active_view(self):
        p = self.active_page()
        if p is None:
            return None
        return SimpleNamespace(view_id="view-1", page_id=p.page_id, source_id=p.source_id)

    def create_page(self, page_kind, *, source_id=None, parent_page_id=None, params=None, title="",
                    open_view=False, activate=False):
        pid = f"page-created-{len(self.created_pages) + 1}"
        rec = SimpleNamespace(
            page_id=pid,
            source_id=source_id,
            parent_page_id=parent_page_id,
            page_kind=page_kind,
            title=title,
            state_version=1,
            provenance={"params": dict(params or {})},
        )
        self._pages[pid] = rec
        self.created_pages.append(rec)
        return {"ok": True, "code": "ok", "message": "created", "page_id": pid, "source_id": source_id}


class _FakeData:
    def __init__(self, raw_map: dict) -> None:
        self.raw_map = dict(raw_map)

    def capture_view_data(self, page_id: str, scope: str = "displayed_current", *, include_source_transforms=True):
        return self.raw_map.get((str(page_id), str(scope))) or self.raw_map.get(str(page_id))


def _make_runtime(tmp_dir: Path, snapshot: DataSnapshot, *, raw_snapshot: DataSnapshot = None,
                  page_params: dict = None, level: AuthorizationLevel = AuthorizationLevel.AUTO,
                  extra_pages: dict = None):
    source_id = snapshot.source_id
    page = SimpleNamespace(
        page_id=snapshot.page_id or "page-1",
        source_id=source_id,
        page_kind="builtin:volume3d",
        title="Test Volume",
        state_version=1,
        provenance={"params": dict(page_params or {})},
    )
    pages = {page.page_id: page}
    if extra_pages:
        pages.update(extra_pages)
    sources = [SimpleNamespace(source_id=source_id, display_name="Sample")]
    ws = _FakeWorkspace(pages, sources)
    raw_map = {page.page_id: snapshot}
    if raw_snapshot is not None:
        raw_map[(page.page_id, "source_raw")] = raw_snapshot
    data_svc = _FakeData(raw_map)
    ctx = _FakeCtx(tmp_dir)
    rt = AgentRuntime(ctx, workspace=ws, data=data_svc, session_root=tmp_dir / "sessions")
    rt.auth.set_level(level)
    rt._snapshot_for_page = lambda pid: (raw_map.get(str(pid)), "view-1")
    rt._page_views = lambda pid: [SimpleNamespace(view_id="view-1", page_id=str(pid), source_id=source_id)]
    rt.set_session_target(rt.active_session_id, source_id, page.page_id)
    rt.toggle_source(rt.active_session_id, source_id, True)
    return rt, ws, raw_map, page


def _make_3d_snap(arr: np.ndarray, *, axes=None, page_id="page-1", source_id="src-1",
                  gen=1, frame_index=None, rotation_deg=0.0, e_flipped=False, mask=None,
                  scope=DataScope.DISPLAYED_CURRENT, scan=None, kind=DataKind.VOLUME_3D):
    if axes is None:
        axes = (
            AxisSpec("X", "kx", "Å⁻¹", np.linspace(-1.0, 1.0, arr.shape[0]), True, True),
            AxisSpec("Y", "ky", "Å⁻¹", np.linspace(-2.0, 2.0, arr.shape[1]), True, True),
            AxisSpec("E", "E", "eV", np.linspace(-0.5, 0.5, arr.shape[2]), True, True),
        )
    return DataSnapshot(
        scope=scope,
        kind=kind,
        source_id=source_id,
        array=arr,
        axes=axes,
        data_generation=gen,
        page_id=page_id,
        view_id="view-1",
        frame_index=frame_index,
        rotation_deg=rotation_deg,
        e_flipped=e_flipped,
        mask=mask,
        scan=scan,
    )


class AgentEvidenceAndReviewTests(unittest.TestCase):
    def _tmp(self) -> tempfile.TemporaryDirectory:
        return tempfile.TemporaryDirectory()

    # S1: X/Y calibrated, E uncalibrated; length mismatch rejected for physical selection; no invented units
    def test_s1_axis_calibration_and_length_mismatch(self):
        with self._tmp() as td:
            arr = np.arange(5 * 4 * 6, dtype=np.float64).reshape(5, 4, 6) + 1.0
            axes = (
                AxisSpec("X", "kx", "Å⁻¹", np.linspace(-1.0, 1.0, 5), True, True),
                AxisSpec("Y", "ky", "Å⁻¹", np.linspace(-2.0, 2.0, 4), True, True),
                AxisSpec("E", "E", "", np.arange(6, dtype=np.float64), True, True),
            )
            snap = _make_3d_snap(arr, axes=axes)
            rt, _ws, raw_map, page = _make_runtime(Path(td), snap)
            try:
                brief = _snapshot_brief(snap)
                self.assertEqual(brief["axes"][0]["source"], "axis")
                self.assertTrue(brief["axes"][0]["physical_selectable"])
                self.assertEqual(brief["axes"][2]["source"], "uncalibrated")
                self.assertFalse(brief["axes"][2]["physical_selectable"])
                self.assertEqual(brief["axes"][2]["unit"], "")

                # Physical X/Y selection succeeds even though E is uncalibrated.
                res = rt.execute_tool("measure", {
                    "operation": "stats",
                    "units": "physical",
                    "boxes": [[-0.5, 0.5, -1.0, 1.0]],
                })
                self.assertTrue(res["ok"], res)
                self.assertEqual(res["evidence"]["axes"]["E"]["unit"], "")
                self.assertEqual(res["evidence"]["axes"]["E"]["source"], "uncalibrated")

                # Physical range on uncalibrated E is rejected explicitly.
                bad_e = rt.execute_tool("measure", {
                    "operation": "stats",
                    "units": "physical",
                    "ranges": {"E": [0.0, 2.0]},
                })
                self.assertFalse(bad_e["ok"])
                self.assertEqual(bad_e["error_code"], "invalid_arguments")
                self.assertEqual(bad_e["reason"], "uncalibrated_axis")
                self.assertIs(bad_e["executed"], False)

                # Index E still works.
                ok_idx = rt.execute_tool("measure", {
                    "operation": "stats",
                    "units": "index",
                    "ranges": {"E": [1, 3]},
                })
                self.assertTrue(ok_idx["ok"])
                self.assertEqual(ok_idx["evidence"]["selection"]["actual_index_ranges"]["E"], [1, 3])

                # Length-mismatched axis that still declares a unit MUST NOT allow physical selection.
                bad_axes = (
                    AxisSpec("X", "kx", "Å⁻¹", np.linspace(-1.0, 1.0, 9), True, True),  # mismatch: 9 vs 5
                    AxisSpec("Y", "ky", "Å⁻¹", np.linspace(-2.0, 2.0, 4), True, True),
                    AxisSpec("E", "E", "eV", np.linspace(-0.5, 0.5, 6), True, True),
                )
                bad_snap = _make_3d_snap(arr, axes=bad_axes)
                raw_map[page.page_id] = bad_snap
                bad_brief = _snapshot_brief(bad_snap)
                self.assertEqual(bad_brief["axes"][0]["source"], "length_mismatch")
                self.assertFalse(bad_brief["axes"][0]["calibrated"])
                self.assertFalse(bad_brief["axes"][0]["physical_selectable"])

                bad_x = rt.execute_tool("measure", {
                    "operation": "stats",
                    "units": "physical",
                    "ranges": {"X": [-0.5, 0.5]},
                })
                self.assertFalse(bad_x["ok"])
                self.assertEqual(bad_x["error_code"], "invalid_arguments")
                self.assertEqual(bad_x["reason"], "uncalibrated_axis")
                self.assertEqual(bad_x["coordinate_source"], "length_mismatch")
            finally:
                rt.close()

    # S2: All 6 spatial axis permutations, descending & non-uniform coords, overlapping multi-boxes, NaNs, clipping
    def test_s2_axis_orders_nonuniform_overlap_nan_and_clipping(self):
        with self._tmp() as td:
            rng = np.random.default_rng(42)
            base_arr = rng.uniform(1.0, 10.0, size=(6, 5, 4))
            base_arr[2, 2, 1] = np.nan
            x_vals = np.array([-1.0, -0.7, -0.1, 0.2, 0.5, 1.2])  # non-uniform ascending
            y_vals = np.array([2.0, 1.0, 0.2, -0.8, -1.5])         # non-uniform descending
            e_vals = np.array([0.5, 0.1, -0.2, -0.9])              # descending
            base_axes = {
                "X": AxisSpec("X", "kx", "Å⁻¹", x_vals, True, False),
                "Y": AxisSpec("Y", "ky", "Å⁻¹", y_vals, True, False),
                "E": AxisSpec("E", "E", "eV", e_vals, True, False),
            }
            role_idx = {"X": 0, "Y": 1, "E": 2}
            # Independent reference for union of overlapping boxes + E range + NaN exclusion
            ref_mask = np.zeros_like(base_arr, dtype=bool)
            for x0, x1, y0, y1 in ((1, 3, 1, 3), (2, 4, 2, 3)):
                ref_mask[x0:x1 + 1, y0:y1 + 1, 1:3] = True
            ref_vals = base_arr[ref_mask]
            ref_finite = ref_vals[np.isfinite(ref_vals)]
            expected_selected = int(np.count_nonzero(ref_mask))
            expected_valid = int(ref_finite.size)
            expected_mean = float(ref_finite.mean())
            expected_total = float(ref_finite.sum())

            for perm in itertools.permutations(("X", "Y", "E")):
                order = [role_idx[r] for r in perm]
                perm_arr = np.transpose(base_arr, order)
                perm_axes = tuple(base_axes[r] for r in perm)
                snap = _make_3d_snap(perm_arr, axes=perm_axes)
                rt, _ws, _rm, _pg = _make_runtime(Path(td), snap)
                try:
                    res = rt.execute_tool("measure", {
                        "operation": "stats",
                        "units": "index",
                        "roi_axes": ["X", "Y"],
                        "boxes": [[1, 3, 1, 3], [2, 4, 2, 3]],
                        "ranges": {"E": [1, 2]},
                    })
                    self.assertTrue(res["ok"], f"perm={perm}: {res}")
                    self.assertEqual(res["evidence"]["samples"]["selected_count"], expected_selected)
                    self.assertEqual(res["evidence"]["samples"]["valid_count"], expected_valid)
                    self.assertEqual(res["evidence"]["samples"]["excluded_count"], expected_selected - expected_valid)
                    self.assertAlmostEqual(res["mean"], expected_mean, places=10)
                    self.assertAlmostEqual(res["total"], expected_total, places=10)
                    # Overlapping boxes counted as union pixels, not sum of areas.
                    self.assertEqual(res["evidence"]["selection"]["box_union_pixels"], 11)
                finally:
                    rt.close()

            # Physical descending/non-uniform + partial clipping warning + empty clip rejected
            snap = _make_3d_snap(base_arr, axes=(base_axes["X"], base_axes["Y"], base_axes["E"]))
            rt, _ws, _rm, _pg = _make_runtime(Path(td), snap)
            try:
                clipped = rt.execute_tool("measure", {
                    "operation": "stats",
                    "units": "physical",
                    "ranges": {"X": [0.0, 99.0], "Y": [-1.0, 1.5]},
                })
                self.assertTrue(clipped["ok"])
                self.assertTrue(clipped["evidence"]["selection"]["clipped"])
                self.assertIn("X", clipped["evidence"]["selection"]["clipped_axes"])
                self.assertEqual(clipped["evidence"]["selection"]["actual_index_ranges"]["X"], [3, 5])
                self.assertEqual(clipped["evidence"]["selection"]["actual_index_ranges"]["Y"], [1, 3])

                empty = rt.execute_tool("measure", {
                    "operation": "stats",
                    "units": "physical",
                    "ranges": {"X": [50.0, 60.0]},
                })
                self.assertFalse(empty["ok"])
                self.assertEqual(empty["error_code"], "input_unavailable")
                self.assertEqual(empty["reason"], "empty_range")
            finally:
                rt.close()

    # S3: Border window leak regression fix + swap candidate/control flips delta_mean & verdict
    def test_s3_border_stays_in_normal_window_and_review_swap(self):
        with self._tmp() as td:
            arr = np.full((12, 12, 8), 2.0, dtype=np.float64)
            # Signal box in [4:7, 4:7], active E window [2:4]
            arr[4:7, 4:7, 2:5] = 10.0
            # Out-of-window layers (E=0,1,5,6,7) have huge intensity!
            arr[:, :, 0:2] = 9999.0
            arr[:, :, 5:8] = 9999.0

            snap = _make_3d_snap(arr)
            rt, _ws, _rm, _pg = _make_runtime(Path(td), snap)
            try:
                sig = rt.execute_tool("measure", {
                    "operation": "stats",
                    "units": "index",
                    "roi_axes": ["X", "Y"],
                    "boxes": [[4, 6, 4, 6]],
                    "ranges": {"E": [2, 4]},
                    "border": 1,
                })
                self.assertTrue(sig["ok"])
                # Background in E=[2,4] MUST be exactly 2.0 (not polluted by 9999.0 outside window!)
                self.assertAlmostEqual(sig["mean"], 10.0, places=10)
                self.assertAlmostEqual(sig["border"]["mean"], 2.0, places=10)
                self.assertEqual(sig["border"]["count"], (25 - 9) * 3)

                rev = rt.execute_tool("preview", {
                    "result_id": sig["result_id"],
                    "review": {"signal_id": sig["result_id"], "control": "border", "expected": "higher"},
                })
                self.assertTrue(rev["ok"])
                self.assertEqual(rev["review"]["status"], "supports")
                self.assertAlmostEqual(rev["review"]["delta_mean"], 8.0, places=10)

                # Region comparison & swap
                ctrl = rt.execute_tool("measure", {
                    "operation": "stats",
                    "units": "index",
                    "roi_axes": ["X", "Y"],
                    "boxes": [[0, 2, 0, 2]],
                    "ranges": {"E": [2, 4]},
                })
                self.assertTrue(ctrl["ok"])
                r_hi = rt.execute_tool("preview", {
                    "result_id": sig["result_id"],
                    "review": {
                        "signal_id": sig["result_id"],
                        "control": "region",
                        "control_id": ctrl["result_id"],
                        "expected": "higher",
                    },
                })
                self.assertEqual(r_hi["review"]["status"], "supports")
                self.assertAlmostEqual(r_hi["review"]["delta_mean"], 8.0, places=10)

                # Swap signal and control with same expected="higher" -> contradicts!
                r_swap = rt.execute_tool("preview", {
                    "result_id": ctrl["result_id"],
                    "review": {
                        "signal_id": ctrl["result_id"],
                        "control": "region",
                        "control_id": sig["result_id"],
                        "expected": "higher",
                    },
                })
                self.assertEqual(r_swap["review"]["status"], "contradicts")
                self.assertAlmostEqual(r_swap["review"]["delta_mean"], -8.0, places=10)

                # Equal region means -> inconclusive
                ctrl_eq = rt.execute_tool("measure", {
                    "operation": "stats",
                    "units": "index",
                    "roi_axes": ["X", "Y"],
                    "boxes": [[8, 10, 8, 10]],
                    "ranges": {"E": [2, 4]},
                })
                r_eq = rt.execute_tool("preview", {
                    "result_id": ctrl["result_id"],
                    "review": {
                        "signal_id": ctrl["result_id"],
                        "control": "region",
                        "control_id": ctrl_eq["result_id"],
                        "expected": "higher",
                    },
                })
                self.assertEqual(r_eq["review"]["status"], "inconclusive")
                self.assertIn("equal_means", r_eq["review"]["reasons"])
            finally:
                rt.close()

    # S4: Visual pointing alignment, out-of-layer mismatch, non-monotonic rejection, MCP image decline
    def test_s4_pointing_alignment_mismatch_and_image_declined(self):
        with self._tmp() as td:
            arr = np.ones((10, 10, 6), dtype=np.float64)
            arr[4:6, 4:6, 2] = 5.0
            snap = _make_3d_snap(arr)
            rt, _ws, _rm, _pg = _make_runtime(Path(td), snap)
            try:
                obs = rt.execute_tool("observe_plot", {"plane": "xy", "indices": [2]})
                self.assertTrue(obs["ok"], obs)
                img_id = obs["image_id"]

                # Aligned pointing: profile extracts full E range containing layer 2
                prof = rt.execute_tool("measure", {
                    "operation": "profile",
                    "axis": "E",
                    "image_id": img_id,
                    "panel": 1,
                    "region": [0.4, 0.4, 0.6, 0.6],
                })
                self.assertTrue(prof["ok"])
                self.assertEqual(prof["evidence"]["visual"]["status"], "aligned")
                self.assertEqual(prof["evidence"]["visual"]["pointing_layer"], 2)
                self.assertEqual(prof["evidence"]["visual"]["normal_range"], [0, 5])

                # Wrong layer: panel was layer 2, but measure restricts E to [4, 5] -> mismatch!
                wrong_layer = rt.execute_tool("measure", {
                    "operation": "stats",
                    "image_id": img_id,
                    "panel": 1,
                    "region": [0.4, 0.4, 0.6, 0.6],
                    "ranges": {"E": [4, 5]},
                })
                self.assertTrue(wrong_layer["ok"])
                self.assertEqual(wrong_layer["evidence"]["visual"]["status"], "mismatch")
                self.assertEqual(wrong_layer["evidence"]["visual"]["reason"], "layer_out_of_range")

                # Non-monotonic axis refuses pointing
                nm_axes = (
                    AxisSpec("X", "kx", "Å⁻¹", np.array([0.0, 2.0, 1.0, 3.0, 4.0, 5.0, 6.0, 7.0, 8.0, 9.0]), False, False),
                    AxisSpec("Y", "ky", "Å⁻¹", np.linspace(-1.0, 1.0, 10), True, True),
                    AxisSpec("E", "E", "eV", np.linspace(-0.5, 0.5, 6), True, True),
                )
                nm_snap = _make_3d_snap(arr, axes=nm_axes)
                with self.assertRaises(Rejected):
                    plot.render_snapshot_plot(nm_snap, args={"plane": "xy", "indices": [2]})

                # MCP declines image -> pure numeric measure still works without image resend
                rt.confirm_mcp_image = lambda _msg: False
                mcp = McpSession(rt, client="test-client")
                declined = mcp.call("observe_plot", {"plane": "xy", "indices": [2]})
                self.assertFalse(declined["ok"])
                self.assertEqual(declined["error_code"], "image_declined")
                numeric = mcp.call("measure", {"operation": "stats", "ranges": {"E": [2, 2]}})
                self.assertTrue(numeric["ok"])
                self.assertEqual(numeric["evidence"]["visual"]["status"], "not_used")
            finally:
                rt.close()

    # S5: Scan with temperature axis, missing frames kept as None (not 0), stale data_generation rejected
    def test_s5_scan_temperature_missing_frames_and_generation_change(self):
        with self._tmp() as td:
            ex_a, _ex_b = pair(3)
            vol = ex_a.data.astype(np.float64).copy()
            vol[..., 2] = np.nan  # missing frame #2
            temp_vals = np.array([2.0, 40.0, 80.0, 120.0, 300.0])
            axes = (
                AxisSpec("X", "kx", "Å⁻¹", ex_a.coords["X"], True, False),
                AxisSpec("Y", "ky", "Å⁻¹", ex_a.coords["Y"], True, True),
                AxisSpec("E", "E", "eV", ex_a.coords["E"], True, False),
            )
            scan_spec = ScanAxisSpec("temperature", "Temperature", "K", temp_vals, True, 5)
            raw_snap = _make_3d_snap(vol, axes=axes, scope=DataScope.SOURCE_RAW, scan=scan_spec, kind=DataKind.VOLUME_4D)
            disp_snap = _make_3d_snap(vol[..., 0], axes=axes, frame_index=0, gen=1)
            rt, ws, raw_map, page = _make_runtime(Path(td), disp_snap, raw_snapshot=raw_snap)
            try:
                res = rt.execute_tool("measure", {
                    "operation": "scan",
                    "units": "index",
                    "roi_axes": ["X", "Y"],
                    "boxes": [ex_a.box],
                    "ranges": {"E": ex_a.window},
                })
                self.assertTrue(res["ok"], res)
                self.assertEqual(res["evidence"]["target"]["scan_type"], "temperature")
                self.assertEqual(res["evidence"]["target"]["scan_unit"], "K")
                self.assertEqual(res["evidence"]["samples"]["frame_count"], 5)
                self.assertEqual(res["evidence"]["samples"]["valid_frames"], 4)
                self.assertEqual(res["evidence"]["samples"]["missing_frames"], 1)
                stored = rt._measure_results[res["result_id"]]
                self.assertEqual(stored["curve"]["x_axis_key"], "temperature")
                self.assertIsNone(stored["curve"]["y"][2])  # NOT 0.0!
                ref = ex_a.reference()
                for idx in (0, 1, 3, 4):
                    self.assertAlmostEqual(stored["curve"]["y"][idx], float(ref[idx]), places=5)

                # Single frame stats linked to scan review marks single_frame_only
                sig = rt.execute_tool("measure", {
                    "operation": "stats",
                    "units": "index",
                    "roi_axes": ["X", "Y"],
                    "boxes": [ex_a.box],
                    "ranges": {"E": ex_a.window},
                    "border": 1,
                })
                rev = rt.execute_tool("preview", {
                    "result_id": res["result_id"],
                    "review": {"signal_id": sig["result_id"], "control": "border", "expected": "higher"},
                })
                self.assertTrue(rev["ok"])
                self.assertEqual(rev["review"]["scope_note"], "single_frame_only")
                self.assertEqual(rev["review"]["covered_frame_index"], 0)

                # Changing data_generation invalidates previous result_id
                raw_map[page.page_id] = _make_3d_snap(vol[..., 0], axes=axes, frame_index=0, gen=2)
                stale = rt.execute_tool("preview", {"result_id": sig["result_id"]})
                self.assertFalse(stale["ok"])
                self.assertEqual(stale["error_code"], "stale_target")
                self.assertEqual(stale["reason"], "data_generation_changed")
            finally:
                rt.close()

    def test_grouped_peaks_intersect_quality_and_discrete_visual_layers(self):
        with self._tmp() as td:
            data = np.ones((3, 3, 3))
            data[1, 1, 1] = 1000
            mask = data != 1000
            rt, _, raw, pg = _make_runtime(Path(td), _make_3d_snap(data, mask=mask))
            self.addCleanup(rt.close)
            args = dict(operation="peaks", axis="E", roi_axes=["X", "Y"], boxes=[[0, 2, 0, 2]])
            regular = rt.execute_tool("measure", args)
            grouped = rt.execute_tool("measure", dict(args, grouped=True))
            self.assertEqual(regular["measured"]["peaks"][0]["value"], 3)
            self.assertEqual(grouped["evidence"]["samples"]["valid_count"], 26)
            with self.subTest("masked peak"):
                self.assertEqual(grouped["measured"]["groups"][0]["peaks"][0]["value"], 3)
            self.assertEqual(data[1, 1, 1], 1000)
            for missing in (False, True):
                volume = np.ones((10, 10, 6))
                if missing:
                    volume[2:8, 2:8, 2] = np.nan
                raw[pg.page_id] = _make_3d_snap(volume)
                obs = rt.execute_tool("observe_plot", {"plane": "xy", "indices": [2]})
                self.assertTrue(obs["ok"], obs)
                for layers in ([1, 3], [1, 2, 3], [4, 5]):
                    with self.subTest(missing=missing, layers=layers):
                        res = rt.execute_tool("measure", dict(
                            operation="peaks", axis="E", image_id=obs["image_id"], panel=1,
                            region=[0.4, 0.4, 0.6, 0.6], layers=layers))
                        self.assertTrue(res["ok"], res)
                        visual = res["evidence"]["visual"]
                        expected = "aligned" if 2 in layers and not missing else "mismatch"
                        self.assertEqual(visual["status"], expected, visual)

    def test_scan_replays_keep_erase_and_per_frame_validity(self):
        with self._tmp() as td:
            data = np.ones((3, 3, 3, 3))
            scan = ScanAxisSpec("temperature", "Temperature", "K", np.array([2., 40., 110.]), True, 3)
            source = _make_3d_snap(data, scope=DataScope.SOURCE_RAW, kind=DataKind.VOLUME_4D, scan=scan)
            rt, _, _, pg = _make_runtime(Path(td), _make_3d_snap(data[..., 0]), raw_snapshot=source)
            self.addCleanup(rt.close)
            for operation, count in ((None, 27), ("crop", 8), ("erase", 19)):
                boxes = [dict(view="3d", axes=["X", "Y", "E"], bounds=[-1, 0, -2, 0, -0.5, 0],
                              operation=operation)] if operation else []
                pg.provenance["params"]["crop_regions"] = boxes
                for quality in (False, True):
                    with self.subTest(operation=operation, quality=quality):
                        mask = np.ones_like(data, dtype=bool)
                        if quality:
                            mask[..., 0] = False
                            mask[0, 0, 0, 1] = False
                            mask[2, 2, 2, 2] = False
                        rt.data.raw_map[(pg.page_id, "source_raw")] = replace(source, mask=mask)
                        res = rt.execute_tool("measure", {"operation": "scan"})
                        self.assertTrue(res["ok"], res)
                        got = [item["total"] for item in res["measured"]["checks"]]
                        expected = [None, count - int(operation != "erase"), count - int(operation != "crop")]
                        self.assertEqual(got, expected if quality else [count] * 3)
                        self.assertEqual(res["evidence"]["samples"]["valid_count"], sum(n or 0 for n in got))
            self.assertTrue(np.all(data == 1))

    def test_map_axis_order_applies_to_mask_measure_and_oneshot(self):
        with self._tmp() as td:
            rt, _, raw, pg = _make_runtime(Path(td), _make_3d_snap(np.ones((2, 2, 2))))
            self.addCleanup(rt.close)
            for nx in (3, 4):
                rows = np.arange(3 * nx, dtype=float).reshape(3, nx)
                x = np.array([3., 1., -2., -6.])[:nx]
                axes = (AxisSpec("X", "kx", "Å⁻¹", x, True, False),
                        AxisSpec("Y", "ky", "Å⁻¹", np.array([-2., 0., 1.]), True, False))
                for order in (None, (1, 0), (0, 1)):
                    with self.subTest(nx=nx, order=order):
                        arr = rows.T if order == (0, 1) else rows
                        snap = _make_3d_snap(arr, axes=axes, kind=DataKind.MAP_2D)
                        if order is not None:
                            snap = replace(snap, metadata={"array_axis_order": order})
                        raw[pg.page_id] = snap
                        spec = dict(name="sample", page_id=pg.page_id, kind="map2d", ranges={"X": [3, 3]})
                        resolved = rt._resolve_oneshot_input(spec, rt.active_session())
                        self.assertEqual(resolved["data"].shape, (1, 3))
                        np.testing.assert_array_equal(resolved["data"][0], rows[:, 0])
                        self.assertEqual(resolved["data"].sum(), 9 if nx == 3 else 12)
                        raw[pg.page_id] = replace(snap, mask=arr != nx)
                        result = rt.execute_tool("measure", dict(operation="profile", axis="X"))
                        self.assertTrue(result["ok"], result)
                        curve = rt._measure_results[result["result_id"]]["curve"]
                        np.testing.assert_array_equal(curve["x"], x)
                        np.testing.assert_allclose(curve["y"], np.where(rows == nx, 0., rows).sum(axis=0))
                        selected = rt._resolve_oneshot_input(spec, rt.active_session())
                        self.assertTrue(np.isnan(selected["data"][0, 1]))
                        self.assertEqual(_snapshot_brief(snap)["axes"][0]["expected_size"], nx)

    def test_scan_peak_means_permuted_axes_invalid_frames_and_generation(self):
        with self._tmp() as td:
            # Stored E,Y,X,T. E=+0.4 has one valid value 9, whereas E=+0.1
            # has two 6s; summing rather than averaging picks the wrong peak.
            values = np.zeros((3, 2, 2, 5))
            values[:, :, 0, :] = np.array([[9., 900.], [6., 6.], [1., 1.]])[..., None]
            values[1, :, 1, :] = 5.
            valid = np.ones_like(values, dtype=bool)
            valid[0, 1, 0, :] = False
            values[:, :, 0, 1] = 2.
            values[2, :, 0, 2] = 9.
            valid[:, :, 0, 3] = False
            values[2, :, 0, 4] = 11.
            axes = (AxisSpec("E", "E", "eV", np.array([.4, .1, -.35]), True, False),
                    AxisSpec("Y", "ky", "Å⁻¹", np.array([0., .5]), True, True),
                    AxisSpec("X", "kx", "Å⁻¹", np.array([1., -1.]), True, True))
            times = np.array([1., 2., 4., 8., 12.])
            raw = _make_3d_snap(values, axes=axes, mask=valid, scope=DataScope.SOURCE_RAW,
                                kind=DataKind.VOLUME_4D, scan=ScanAxisSpec("temperature", "T", "K", times, True, 5))
            display = _make_3d_snap(np.zeros((2, 2, 3)))
            rt, ws, pages, pg = _make_runtime(Path(td), display, raw_snapshot=raw)
            self.addCleanup(rt.close)
            args = dict(operation="scan_peaks", units="physical", axis="E", ranges={"E": [-.4, .5]},
                        regions=[dict(id="high", ranges={"X": [.9, 1.1]}),
                                 dict(id="low", ranges={"X": [-1.1, -.9]})])
            diff = dict(left="high", right="low", baseline_before=2., unit="meV")
            with patch.object(rt.data, "capture_view_data", wraps=rt.data.capture_view_data) as capture:
                res = rt.execute_tool("measure", dict(args, difference=diff))
                capture.assert_called_once_with(page_id=pg.page_id, scope="source_raw", include_source_transforms=False)
            self.assertTrue(res["ok"], res)
            m = res["measured"]
            self.assertEqual((m["baseline"], m["scan_unit"]), (300., "K"))
            self.assertEqual([r["status"]["high"] for r in m["rows"]], ["ok", "flat", "tied", "missing", "ok"])
            self.assertEqual([r["change"] for r in m["rows"]], [0., None, None, None, -750.])
            self.assertEqual([r["peaks"]["low"] for r in m["rows"]], [100.] * 5)
            for change in (dict(baseline_before=1.), dict(unit="fs"), dict(right="unknown")):
                failed = rt.execute_tool("measure", dict(args, difference=dict(diff, **change)))
                self.assertFalse(failed["ok"])
                self.assertNotIn("result_id", failed)
            grouped = rt.execute_tool("measure", args)
            saved = rt.execute_tool("commit_result", dict(
                result_id=grouped["result_id"], criterion="individual series", artifact="scan_curve",
                request_id="group"))
            self.assertTrue(saved["ok"], saved)
            self.assertEqual(saved["parent_page_id"], pg.page_id)
            self.assertEqual(ws.get_page(saved["result_page_id"]).parent_page_id, pg.page_id)
            curves = ws.get_page(saved["result_page_id"]).provenance["params"]["curves"]
            self.assertEqual([item["label"] for item in curves["series"]], ["high", "low"])
            self.assertEqual(curves["series"][0]["x_data"], times.tolist())
            pages[pg.page_id] = replace(display, data_generation=2)
            stale = rt.execute_tool("commit_result", dict(
                result_id=res["result_id"], criterion="old", artifact="scan_curve", request_id="stale"))
            self.assertEqual(stale["error_code"], "stale_target")
            self.assertEqual(len(ws.created_pages), 1)

    def test_oneshot_binds_result_revision_frames_and_axes(self):
        with self._tmp() as td:
            data = np.arange(54.).reshape(3, 2, 3, 3)
            scan = ScanAxisSpec("time", "t", "fs", np.array([8., 2., -1.]), True, 3)
            snap = _make_3d_snap(data, kind=DataKind.VOLUME_4D, scan=scan)
            rt, _, raw, pg = _make_runtime(Path(td), snap)
            self.addCleanup(rt.close)
            session = rt.active_session()
            spec = dict(name="v", kind="volume4d", page_id=pg.page_id)
            def resolve(**kwargs):
                return rt._resolve_oneshot_input(dict(spec, **kwargs), session)
            with self.subTest("frames"):
                frames = resolve(frames=[2, 0])
                np.testing.assert_array_equal(frames["data"], data[..., [2, 0]])
                np.testing.assert_array_equal(frames["axes"][-1]["indices"], [2, 0])
                np.testing.assert_array_equal(frames["axes"][-1]["values"], [-1, 8])
            for request in (dict(frames=[3]), dict(reference=[0]), dict(revision="expired"),
                            dict(result_id="nonexistent"), dict(source_id="other")):
                with self.subTest(request=request), self.assertRaises(Rejected):
                    resolve(**request)
            raw[pg.page_id] = _make_3d_snap(data[..., 0])
            profile = rt.execute_tool("measure", dict(operation="profile", axis="E"))
            ref = dict(name="line", result_id=profile["result_id"], kind="curve")
            result = rt._resolve_oneshot_input(ref, session)
            np.testing.assert_allclose(result["data"], data[..., 0].sum(axis=(0, 1)))
            self.assertEqual(result["axes"][0]["unit"], "eV")
            projected = rt.execute_tool("measure", dict(operation="map", axis="E"))
            m = rt._resolve_oneshot_input(dict(ref, result_id=projected["result_id"], kind="map2d"), session)
            np.testing.assert_allclose(m["data"], data[..., 0].sum(axis=2))
            other = rt.create_session("other", activate=False, persist=False)
            with self.assertRaises(Rejected) as denied:
                rt._resolve_oneshot_input(ref, other)
            self.assertEqual(denied.exception.code, "not_authorized")
            raw[pg.page_id] = replace(raw[pg.page_id], data_generation=2)
            with self.assertRaises(Rejected) as stale:
                rt._resolve_oneshot_input(ref, session)
            self.assertEqual(stale.exception.code, "stale_target")

    # S6, S7, S8: Disputes block commit & bypassing, goal mode isolates disputed criterion, explicit override works
    def test_s6_s7_s8_dispute_gating_goal_isolation_and_numeric_path(self):
        with self._tmp() as td:
            arr = np.full((10, 10, 5), 10.0, dtype=np.float64)
            arr[1:3, 1:3, :] = 1.0   # "signal" is actually LOWER than control
            arr[6:8, 6:8, :] = 20.0  # "control"
            snap = _make_3d_snap(arr)
            rt, ws, _rm, _pg = _make_runtime(Path(td), snap)
            try:
                # Direct numeric path without review succeeds and tags numeric_only
                direct_map = rt.execute_tool("measure", {"operation": "map", "axis": "E", "ranges": {"E": [1, 2]}})
                self.assertTrue(direct_map["ok"])
                direct_commit = rt.execute_tool("commit_result", {
                    "result_id": direct_map["result_id"],
                    "artifact": "slice_xy",
                    "criterion": "user specified E=1..2",
                    "request_id": "req-direct-1",
                })
                self.assertTrue(direct_commit["ok"])
                self.assertEqual(direct_commit["verification_status"], "numeric_only")

                # Duplicate request_id with same args returns same receipt; different args returns request_conflict
                dup = rt.execute_tool("commit_result", {
                    "result_id": direct_map["result_id"],
                    "artifact": "slice_xy",
                    "criterion": "user specified E=1..2",
                    "request_id": "req-direct-1",
                })
                self.assertTrue(dup["ok"])
                self.assertEqual(dup["result_page_id"], direct_commit["result_page_id"])
                self.assertEqual(len(ws.created_pages), 1)

                conflict = rt.execute_tool("commit_result", {
                    "result_id": direct_map["result_id"],
                    "artifact": "slice_xy",
                    "criterion": "different criterion",
                    "request_id": "req-direct-1",
                })
                self.assertFalse(conflict["ok"])
                self.assertEqual(conflict["error_code"], "request_conflict")

                # Target map + contradicting review
                target_map = rt.execute_tool("measure", {
                    "operation": "map", "axis": "E",
                    "roi_axes": ["X", "Y"], "boxes": [[1, 2, 1, 2]], "ranges": {"E": [1, 2]},
                })
                sig = rt.execute_tool("measure", {
                    "operation": "stats",
                    "roi_axes": ["X", "Y"], "boxes": [[1, 2, 1, 2]], "ranges": {"E": [1, 2]},
                })
                ctrl = rt.execute_tool("measure", {
                    "operation": "stats",
                    "roi_axes": ["X", "Y"], "boxes": [[6, 7, 6, 7]], "ranges": {"E": [1, 2]},
                })

                # Fake self-reported fields rejected
                fake = rt.execute_tool("preview", {
                    "result_id": target_map["result_id"],
                    "review": {"signal_id": sig["result_id"], "control": "region",
                               "control_id": ctrl["result_id"], "expected": "higher", "mean": 999.0},
                })
                self.assertFalse(fake["ok"])
                self.assertEqual(fake["error_code"], "invalid_arguments")

                # Overlapping control -> inconclusive
                ctrl_overlap = rt.execute_tool("measure", {
                    "operation": "stats",
                    "roi_axes": ["X", "Y"], "boxes": [[2, 4, 2, 4]], "ranges": {"E": [1, 2]},
                })
                ov = rt.execute_tool("preview", {
                    "result_id": target_map["result_id"],
                    "review": {"signal_id": sig["result_id"], "control": "region",
                               "control_id": ctrl_overlap["result_id"], "expected": "higher"},
                })
                self.assertTrue(ov["ok"])
                self.assertEqual(ov["review"]["status"], "inconclusive")
                self.assertIn("overlap", ov["review"]["reasons"])

                # Contradicting review records unresolved dispute
                rev = rt.execute_tool("preview", {
                    "result_id": target_map["result_id"],
                    "review": {"signal_id": sig["result_id"], "control": "region",
                               "control_id": ctrl["result_id"], "expected": "higher"},
                })
                self.assertEqual(rev["review"]["status"], "contradicts")

                # Using review_id from target_map on direct_map rejected
                cross_use = rt.execute_tool("commit_result", {
                    "result_id": direct_map["result_id"],
                    "artifact": "slice_xy",
                    "criterion": "misuse review",
                    "request_id": "req-cross-use",
                    "review_id": rev["review"]["review_id"],
                })
                self.assertFalse(cross_use["ok"])
                self.assertEqual(cross_use["error_code"], "invalid_arguments")

                # Unresolved dispute / non-supporting review allows direct write and attaches reference metadata
                disputed_commit = rt.execute_tool("commit_result", {
                    "result_id": target_map["result_id"],
                    "artifact": "slice_xy",
                    "criterion": "keep numeric with dispute metadata",
                    "request_id": "req-disputed-2",
                    "review_id": rev["review"]["review_id"],
                })
                self.assertTrue(disputed_commit["ok"], disputed_commit)
                self.assertEqual(disputed_commit["verification_status"], "numeric_only_with_unresolved_dispute")
                self.assertIn("unresolved_dispute", disputed_commit)
                self.assertEqual(disputed_commit["review"]["status"], "contradicts")
                created_page = ws.get_page(disputed_commit["result_page_id"])
                self.assertIsNotNone(created_page)
                self.assertEqual(
                    created_page.provenance["params"]["verification_status"],
                    "numeric_only_with_unresolved_dispute",
                )
                self.assertIn("unresolved_dispute", created_page.provenance["params"])

                # Omitting review_id on another disputed result also writes directly with unresolved_dispute note
                target_map_2 = rt.execute_tool("measure", {
                    "operation": "map", "axis": "E",
                    "roi_axes": ["X", "Y"], "boxes": [[1, 2, 1, 2]], "ranges": {"E": [1, 2]},
                })
                rev2 = rt.execute_tool("preview", {
                    "result_id": target_map_2["result_id"],
                    "review": {"signal_id": sig["result_id"], "control": "region",
                               "control_id": ctrl["result_id"], "expected": "higher"},
                })
                self.assertEqual(rev2["review"]["status"], "contradicts")
                omitted_rev_commit = rt.execute_tool("commit_result", {
                    "result_id": target_map_2["result_id"],
                    "artifact": "slice_xy",
                    "criterion": "commit without review_id still records dispute metadata",
                    "request_id": "req-disputed-3",
                })
                self.assertTrue(omitted_rev_commit["ok"], omitted_rev_commit)
                self.assertEqual(omitted_rev_commit["verification_status"], "numeric_only_with_unresolved_dispute")
                self.assertIn("unresolved_dispute", omitted_rev_commit)
            finally:
                rt.close()

    # S9: Cross-session & MCP reconnect isolation, context compaction keeps evidence & axes
    def test_s9_isolation_mcp_reconnect_and_compaction(self):
        with self._tmp() as td:
            arr = np.ones((8, 8, 4), dtype=np.float64)
            snap = _make_3d_snap(arr)
            rt, _ws, _rm, _pg = _make_runtime(Path(td), snap)
            try:
                s1 = rt.active_session()
                s2 = rt.create_session("other", activate=False, persist=False)
                rt.set_session_target(s2.id, snap.source_id, snap.page_id)
                rt.toggle_source(s2.id, snap.source_id, True)

                m1 = rt.execute_tool("measure", {"operation": "stats", "ranges": {"E": [0, 1]}}, session_id=s1.id)
                self.assertTrue(m1["ok"])
                compacted = measurement_receipt(m1)
                self.assertIn("evidence", compacted)
                self.assertEqual(compacted["evidence"]["selection"]["actual_index_ranges"]["E"], [0, 1])

                # Cross-session preview denied with not_authorized
                denied = rt.execute_tool("preview", {"result_id": m1["result_id"]}, session_id=s2.id)
                self.assertFalse(denied["ok"])
                self.assertEqual(denied["error_code"], "not_authorized")

                # MCP reconnect creates distinct caller_id -> cannot reuse old result_id
                mcp1 = McpSession(rt, client="client-a")
                mcp2 = McpSession(rt, client="client-a")
                m_mcp = mcp1.call("measure", {"operation": "stats", "ranges": {"E": [0, 1]}})
                self.assertTrue(m_mcp["ok"])
                reused = mcp2.call("preview", {"result_id": m_mcp["result_id"]})
                self.assertFalse(reused["ok"])
                self.assertEqual(reused["error_code"], "not_authorized")

                # Ensure no raw arrays or auth secrets in JSON-serialized receipt
                text = json.dumps(m_mcp, ensure_ascii=False)
                self.assertNotIn("_internal", text)
                self.assertNotIn("caller_id", text)
                self.assertNotIn("border_mask", text)

                # Closing session clears its temporary references
                rt.close_session(s2.id)
                m_s1_still = rt.execute_tool("preview", {"result_id": m1["result_id"]}, session_id=s1.id)
                self.assertTrue(m_s1_still["ok"])
            finally:
                rt.close()


if __name__ == "__main__":
    unittest.main()
