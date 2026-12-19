# -*- coding: utf-8 -*-
"""BandScope Agent 通用分析能力优化测试（阶段 0–3）。"""
from __future__ import annotations

import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("MPLBACKEND", "Agg")

import numpy as np

from bandscope.contracts.data import AxisSpec, DataKind, DataScope, DataSnapshot
from bandscope.builtin.agent.conflicts import ConflictCoordinator, EFFECT_DISPLAY, Operation
from bandscope.builtin.agent.operations import _edc_curve_for_box
from bandscope.builtin.agent.plot import Panel, render_snapshot_plot
from bandscope.builtin.agent.runtime import _snapshot_brief
from bandscope.core.page_selections import PageSelections
from tests.builtin.test_agent_parity2 import Parity2Case


class Stage0PureUnitTests(unittest.TestCase):
    def test_snapshot_brief_returns_structured_axes(self):
        snap = DataSnapshot(
            kind=DataKind.VOLUME_3D,
            scope=DataScope.DISPLAYED_CURRENT,
            source_id="src-1",
            data_generation=1,
            array=np.ones((4, 5, 6), dtype=np.float32),
            axes=(
                AxisSpec(role="X", values=np.linspace(-1.0, 1.0, 4), label="kx", unit="Å⁻¹", is_monotonic=True, is_uniform=True),
                AxisSpec(role="Y", values=np.linspace(-2.0, 2.0, 5), label="ky", unit="Å⁻¹", is_monotonic=True, is_uniform=True),
                AxisSpec(role="E", values=np.arange(6, dtype=float), label="E", unit="", is_monotonic=True, is_uniform=True),
            ),
        )
        brief = _snapshot_brief(snap)
        self.assertTrue(brief["available"])
        self.assertEqual(len(brief["axes"]), 3)
        self.assertIsInstance(brief["axes"][0], dict)
        self.assertEqual(brief["axes"][0]["role"], "X")
        self.assertEqual(brief["axes"][0]["unit"], "Å⁻¹")
        self.assertTrue(brief["axes"][0]["calibrated"])
        self.assertAlmostEqual(brief["axes"][0]["minimum"], -1.0)
        self.assertAlmostEqual(brief["axes"][0]["maximum"], 1.0)
        self.assertFalse(brief["axes"][2]["calibrated"])
        self.assertEqual(brief["axes"][2]["size"], 6)

    def test_edc_curve_for_box_counts_voxels_points_nans_and_uncalibrated_axis(self):
        # 5x6x10 volume; select 2x3 spatial points x 4 energy layers (E indices 2..5) = 24 voxels, 4 EDC points.
        data = np.ones((5, 6, 10), dtype=np.float64)
        for e in range(10):
            data[:, :, e] = float(e + 1)
        ordered = [
            ("X", np.arange(5, dtype=np.float64)),
            ("Y", np.arange(6, dtype=np.float64)),
            ("E", np.arange(10, dtype=np.float64)),
        ]
        mask = np.zeros((5, 6, 10), dtype=bool)
        mask[1:3, 2:5, 2:6] = True
        curve = _edc_curve_for_box(
            data, ordered, mask,
            page_title="WSe2", label="Z1", curve_id="selection:1",
            e_meta={"label": "E", "unit": ""},
        )
        self.assertIsNotNone(curve)
        self.assertEqual(curve["voxel_count"], 24)
        self.assertEqual(curve["point_count"], 4)
        self.assertEqual(len(curve["x_data"]), 4)
        self.assertEqual(curve["x_range"], [2.0, 5.0])
        self.assertEqual(curve["xlabel"], "E (index)")
        self.assertEqual(curve["y_data"], [18.0, 24.0, 30.0, 36.0])

        # With one full energy layer NaN and one partial voxel NaN, plus calibrated eV unit.
        data_nan = data.copy()
        data_nan[:, :, 3] = np.nan
        data_nan[1, 2, 4] = np.nan
        curve_nan = _edc_curve_for_box(
            data_nan, ordered, mask,
            page_title="WSe2", label="Z1", curve_id="selection:1",
            e_meta={"label": "Energy", "unit": "eV"},
        )
        self.assertEqual(curve_nan["voxel_count"], 24 - 6 - 1)
        self.assertEqual(curve_nan["masked_voxel_count"], 24)
        self.assertEqual(curve_nan["point_count"], 3)
        self.assertEqual(curve_nan["xlabel"], "Energy (eV)")
        self.assertEqual(curve_nan["x_range"], [2.0, 5.0])
        self.assertIsNone(curve_nan["y_data"][1])

    def test_plot_3d_zoom_transposes_axes_and_highlight_has_no_double_offset(self):
        # Build a 3D snapshot stored in (E, Y, X) order so transpose to (X, Y, E) is required.
        arr_xye = np.zeros((8, 10, 6), dtype=np.float64)
        arr_xye[5:7, 6:8, 2] = 10.0  # 4 pixels with sum=40, mean=10 at E=2
        arr_eyx = np.transpose(arr_xye, (2, 1, 0))
        snap = DataSnapshot(
            kind=DataKind.VOLUME_3D,
            scope=DataScope.DISPLAYED_CURRENT,
            source_id="src-1",
            data_generation=1,
            array=arr_eyx,
            axes=(
                AxisSpec(role="E", values=np.arange(6, dtype=float), label="E", unit="", is_monotonic=True, is_uniform=True),
                AxisSpec(role="Y", values=np.arange(10, dtype=float), label="Y", unit="", is_monotonic=True, is_uniform=True),
                AxisSpec(role="X", values=np.arange(8, dtype=float), label="X", unit="", is_monotonic=True, is_uniform=True),
            ),
        )
        # First render full XY at E=2, then zoom into region covering x=5..6, y=6..7.
        _png, panels, _meta = render_snapshot_plot(snap, args={"plane": "xy", "indices": [2]})
        self.assertEqual(len(panels), 1)
        panel = panels[0]
        # Normalized region covering indices x in [5, 6] out of 0..7, y in [6, 7] out of 0..9
        # Note v=0 is top (high Y), v=1 is bottom (low Y).
        u0, u1 = 5.1 / 8.0, 6.9 / 8.0
        v0, v1 = 1.0 - 7.9 / 10.0, 1.0 - 6.1 / 10.0
        _png2, zoomed_panels, meta2 = render_snapshot_plot(
            snap, previous=panel, args={"region": [u0, v0, u1, v1], "zoom": True}
        )
        self.assertEqual(len(zoomed_panels), 1)
        region = meta2["region"]
        self.assertEqual(region["indices"], [[5, 6], [6, 7]])
        self.assertEqual(region["valid"], 4)
        self.assertAlmostEqual(region["total"], 40.0)
        self.assertAlmostEqual(region["mean"], 10.0)

    def test_page_selections_instance_uid_distinguishes_reused_id(self):
        store = PageSelections()
        sid1 = store.add("p1", "box-a")
        uid1 = store.entry("p1", sid1).instance_uid
        rev1 = store.creation_revision("p1")
        store.remove("p1", sid1)
        sid2 = store.add("p1", "box-a")
        uid2 = store.entry("p1", sid2).instance_uid
        rev2 = store.creation_revision("p1")
        self.assertEqual(sid1, sid2)
        self.assertNotEqual(uid1, uid2)
        self.assertGreater(rev2, rev1)

    def test_conflict_coordinator_ensure_task_preserves_state(self):
        coord = ConflictCoordinator()
        coord.note_task_start("s1", "t1", {"source_id": "src1", "page_id": "p1"})
        op = Operation(session_id="s1", task_id="t1", effect=EFFECT_DISPLAY,
                       source_id="src1", page_id="p1", payload={"k": 1})
        coord.decide(op)
        before_writes = dict(coord._tasks[("s1", "t1")].display_writes)
        self.assertTrue(before_writes)
        coord.ensure_task("s1", "t1", {"source_id": "src1", "page_id": "p1"})
        self.assertEqual(coord._tasks[("s1", "t1")].display_writes, before_writes)


class Stage0RuntimeIntegrationTests(Parity2Case):
    def test_empty_and_missing_third_axis_selection_rejected_and_reuse_changes_revision(self):
        _, page_id, view_id = self.load_home_data()
        desc = self.ar.execute_tool("describe_page", {"page_id": page_id})
        self.assertTrue(desc["ok"], desc)
        self.assertIsInstance(desc["snapshot"]["axes"][0], dict)
        self.assertIn("available_actions", desc)
        rev0 = desc["revision"]

        # 1. Empty params rejected (no default box created).
        empty = self.ar.execute_tool("run_plugin_action", {
            "tool_id": "builtin.crop_selection:add_selection",
            "request_id": "empty-1",
            "params": {"view_id": view_id},
        })
        self.assertFalse(empty["ok"])
        self.assertEqual(empty["error_code"], "invalid_arguments")
        listed = self.ar.execute_tool("builtin.crop_selection:list_selections", {"view_id": view_id})
        self.assertEqual(listed["result"]["entries"], [])

        # 2. 4-element XY bounds on 3D page without full_axes=['E'] rejected.
        snapshot, _, roles, _ = self.page_axes(page_id)
        x = np.asarray(snapshot.axes[roles.index("X")].values, dtype=float)
        y = np.asarray(snapshot.axes[roles.index("Y")].values, dtype=float)
        e = np.asarray(snapshot.axes[roles.index("E")].values, dtype=float)
        xy_only = [float(x[0]), float(x[-1]), float(y[0]), float(y[-1])]
        missing_e = self.ar.execute_tool("run_plugin_action", {
            "tool_id": "builtin.crop_selection:add_selection",
            "request_id": "missing-e-1",
            "params": {"view_id": view_id, "page_id": page_id, "revision": rev0, "bounds": xy_only},
        })
        self.assertFalse(missing_e["ok"], missing_e)
        self.assertEqual(self.ar.execute_tool("builtin.crop_selection:list_selections", {"view_id": view_id})["result"]["entries"], [])

        # 3. Explicit 6-element 3D bounds succeeds.
        e_lo, e_hi = sorted((float(e[1]), float(e[-2])))
        box_6 = [float(x.min()), float(x.max()), float(y.min()), float(y.max()), e_lo, e_hi]
        added = self.ar.execute_tool("run_plugin_action", {
            "tool_id": "builtin.crop_selection:add_selection",
            "request_id": "box6-1",
            "params": {"view_id": view_id, "page_id": page_id, "revision": rev0, "bounds": box_6, "name": "K1"},
        })
        self.assertTrue(added["ok"], added)
        rev1 = self.ar.execute_tool("describe_page", {"page_id": page_id})["revision"]
        self.assertNotEqual(rev1, rev0)

        # 4. Delete and recreate Z1 with identical bounds -> revision MUST change (detects ID reuse).
        crop_plugin = self.runtime.active_instance("builtin.crop_selection").plugin
        crop_plugin._manager.selection_controller.page_selections.remove(page_id, 1)
        rev_after_del = self.ar.execute_tool("describe_page", {"page_id": page_id})["revision"]
        readded = self.ar.execute_tool("run_plugin_action", {
            "tool_id": "builtin.crop_selection:add_selection",
            "request_id": "box6-2",
            "params": {"view_id": view_id, "page_id": page_id, "revision": rev_after_del, "bounds": box_6, "name": "K1"},
        })
        self.assertTrue(readded["ok"], readded)
        rev2 = self.ar.execute_tool("describe_page", {"page_id": page_id})["revision"]
        self.assertNotEqual(rev2, rev1)

        # Using old rev1 must be rejected as stale_target.
        stale = self.ar.execute_tool("run_plugin_action", {
            "tool_id": "builtin.crop_selection:add_selection",
            "request_id": "box6-stale",
            "params": {"view_id": view_id, "page_id": page_id, "revision": rev1, "bounds": box_6},
        })
        self.assertFalse(stale["ok"])
        self.assertEqual(stale["error_code"], "stale_target")

    def test_stage1_draft_preview_ortho_overlay_commit_and_outcome_verification(self):
        _, page_id, view_id = self.load_home_data()
        snapshot, _, roles, _ = self.page_axes(page_id)
        x = np.asarray(snapshot.axes[roles.index("X")].values, dtype=float)
        y = np.asarray(snapshot.axes[roles.index("Y")].values, dtype=float)
        e = np.asarray(snapshot.axes[roles.index("E")].values, dtype=float)
        e_lo, e_hi = sorted((float(e[1]), float(e[-2])))
        box_a = [float(x[0]), float(x[2]), float(y[0]), float(y[2]), e_lo, e_hi]
        box_b = [float(x[-3]), float(x[-1]), float(y[-3]), float(y[-1]), e_lo, e_hi]

        # 1. Draft add/update/rename does NOT mutate formal selections.
        d1 = self.ar.execute_tool("builtin.crop_selection:draft_selections", {
            "op": "add", "view_id": view_id, "page_id": page_id, "bounds": box_a, "name": "DraftA",
        })
        self.assertTrue(d1["ok"], d1)
        d2 = self.ar.execute_tool("builtin.crop_selection:draft_selections", {
            "op": "add", "view_id": view_id, "page_id": page_id, "bounds": box_b, "name": "DraftB",
        })
        self.assertTrue(d2["ok"], d2)
        d_ren = self.ar.execute_tool("builtin.crop_selection:draft_selections", {
            "op": "rename", "page_id": page_id, "selection_id": 1, "name": "K1_draft",
        })
        self.assertTrue(d_ren["ok"], d_ren)
        formal_before = self.ar.execute_tool("builtin.crop_selection:list_selections", {"view_id": view_id})
        self.assertEqual(formal_before["result"]["entries"], [])

        # 2. Ortho plot overlays draft selections on XY top view + XZ/YZ side views.
        obs = self.ar.execute_tool("observe_plot", {
            "page_id": page_id, "plane": "ortho",
            "show_selections": True, "include_draft_selections": True,
        })
        self.assertTrue(obs["ok"], obs)
        self.assertEqual(len(obs["panels"]), 3)
        self.assertEqual(obs["overlay_count"], 2)
        self.assertIn("[draft] K1_draft", obs["overlaid_selections"])
        self.assertIn("[draft] DraftB", obs["overlaid_selections"])

        # 3. Commit draft with stale revision fails; with live revision succeeds & clears draft.
        rev = self.ar.execute_tool("describe_page", {"page_id": page_id})["revision"]
        bad_commit = self.ar.execute_tool("run_plugin_action", {
            "tool_id": "builtin.crop_selection:commit_draft_selections",
            "request_id": "commit-bad",
            "params": {"view_id": view_id, "page_id": page_id, "revision": "stale-rev"},
        })
        self.assertFalse(bad_commit["ok"])
        self.assertEqual(bad_commit["error_code"], "stale_target")

        ok_commit = self.ar.execute_tool("run_plugin_action", {
            "tool_id": "builtin.crop_selection:commit_draft_selections",
            "request_id": "commit-ok",
            "params": {"view_id": view_id, "page_id": page_id, "revision": rev},
        })
        self.assertTrue(ok_commit["ok"], ok_commit)
        self.assertEqual(len(ok_commit["result"]["selection_ids"]), 2)
        formal_after = self.ar.execute_tool("builtin.crop_selection:list_selections", {"view_id": view_id})
        self.assertEqual([e["name"] for e in formal_after["result"]["entries"]], ["K1_draft", "DraftB"])
        draft_after = self.ar.execute_tool("builtin.crop_selection:draft_selections", {"op": "list", "page_id": page_id})
        self.assertEqual(draft_after["result"]["entries"], [])

        # 4. Multi-curve rendering overlays two scan curves and extracts peaks.
        multi_snap = DataSnapshot(
            kind=DataKind.CURVE_1D,
            scope=DataScope.DISPLAYED_CURRENT,
            source_id="src-1",
            data_generation=1,
            array=np.array([1.0, 5.0, 2.0]),
            axes=(AxisSpec(role="T", values=np.array([-100.0, 0.0, 100.0]), label="Delay", unit="fs", is_monotonic=True, is_uniform=True),),
            metadata={
                "curves": [
                    {"label": "K1", "xlabel": "Delay (fs)", "x_data": [-100.0, 0.0, 100.0], "y_data": [1.0, 5.0, 2.0]},
                    {"label": "K2", "xlabel": "Delay (fs)", "x_data": [-100.0, 0.0, 100.0], "y_data": [2.0, 3.0, 9.0]},
                ],
            },
        )
        png, _panels, meta = render_snapshot_plot(multi_snap, title="Scan Comparison")
        self.assertTrue(png.startswith(b"\x89PNG"))
        self.assertEqual(meta["curve_count"], 2)
        self.assertEqual(meta["labels"], ["K1", "K2"])
        self.assertEqual([p["x"] for p in meta["peaks"]], [0.0, 100.0])

        # 5. Normal chat outcome verification catches missing selection after commit.
        rev2 = self.ar.execute_tool("describe_page", {"page_id": page_id})["revision"]
        ctrl, _ = self.controller([
            {"calls": [("c1", "run_plugin_action", {
                "tool_id": "builtin.crop_selection:add_selection",
                "request_id": "verify-1",
                "params": {"view_id": view_id, "page_id": page_id, "revision": rev2, "bounds": box_a},
            })]},
            {"content": "已添加选区。"},
        ])
        ctrl.send("添加一个选区")
        self.assertEqual(ctrl.wait_idle(5), "idle")
        self.assertTrue(ctrl.last_verification["verified"])
        # Now simulate external removal and verify mismatch detection.
        crop_plugin = self.runtime.active_instance("builtin.crop_selection").plugin
        crop_plugin._manager.selection_controller.page_selections.clear_page(page_id)
        recheck = ctrl._verify_turn_outcomes()
        self.assertFalse(recheck["verified"])
        self.assertEqual(recheck["mismatches"][0]["kind"], "selection_missing")

    def test_stage2_selection_crud_slicing_path_denoise_patch_and_scan_curve_overlay(self):
        _, page_id, view_id = self.load_home_data()
        snapshot, _, roles, _ = self.page_axes(page_id)
        x = np.asarray(snapshot.axes[roles.index("X")].values, dtype=float)
        y = np.asarray(snapshot.axes[roles.index("Y")].values, dtype=float)
        e = np.asarray(snapshot.axes[roles.index("E")].values, dtype=float)
        e_lo, e_hi = sorted((float(e[1]), float(e[-2])))
        box1 = [float(x[0]), float(x[1]), float(y[0]), float(y[1]), e_lo, e_hi]
        box2 = [float(x[1]), float(x[-1]), float(y[1]), float(y[-1]), e_lo, e_hi]

        # 1. Selection CRUD: add -> update -> rename -> activate -> remove -> clear.
        rev = self.ar.execute_tool("describe_page", {"page_id": page_id})["revision"]
        a1 = self.ar.execute_tool("builtin.crop_selection:add_selection", {
            "view_id": view_id, "page_id": page_id, "revision": rev, "bounds": box1, "name": "Old",
        })
        self.assertTrue(a1["ok"], a1)
        upd = self.ar.execute_tool("builtin.crop_selection:update_selection", {
            "view_id": view_id, "page_id": page_id, "selection_id": 1, "bounds": box2, "name": "Updated",
        })
        self.assertTrue(upd["ok"], upd)
        self.assertEqual(upd["result"]["name"], "Updated")
        self.assertEqual(upd["result"]["bounds"], box2)
        ren = self.ar.execute_tool("builtin.crop_selection:rename_selection", {
            "view_id": view_id, "page_id": page_id, "selection_id": 1, "name": "K_final",
        })
        self.assertTrue(ren["ok"], ren)
        act = self.ar.execute_tool("builtin.crop_selection:activate_selection", {
            "view_id": view_id, "page_id": page_id, "selection_id": 1,
        })
        self.assertTrue(act["ok"], act)
        rem = self.ar.execute_tool("builtin.crop_selection:remove_selection", {
            "view_id": view_id, "page_id": page_id, "selection_id": 1,
        })
        self.assertTrue(rem["ok"], rem)
        self.assertEqual(rem["result"]["remaining_ids"], [])

        # 2. Single-axis XY slice + E-k path slice from blank draft with two physical coordinates.
        xy_res = self.ar.execute_tool("builtin.slicing:create_axis_slice", {
            "axis": "XY", "source_page_id": page_id,
        })
        self.assertTrue(xy_res["ok"], xy_res)
        xy_page_id = str(xy_res["result"]["page_id"])
        self.assertTrue(xy_page_id)
        for _ in range(4):
            self.app.processEvents()
        p1 = {"x": float(x[0]), "y": float(y[0]), "label": "G"}
        p2 = {"x": float(x[-1]), "y": float(y[-1]), "label": "K"}
        path_res = self.ar.execute_tool("builtin.slicing:generate_path_slice", {
            "source_page_id": xy_page_id,
            "nodes": [p1, p2],
            "thickness": 0.0,
        })
        self.assertTrue(path_res["ok"], path_res)
        path_body = path_res["result"]
        self.assertEqual(path_body["source_page_id"], xy_page_id)
        self.assertEqual(len(path_body["endpoints"]), 2)
        self.assertAlmostEqual(path_body["endpoints"][0]["x"], p1["x"])
        self.assertAlmostEqual(path_body["endpoints"][1]["y"], p2["y"])
        self.assertEqual(path_body["result_axes"], ["k_path", "E"])
        self.assertGreater(path_body["direction"]["length"], 0.0)

        # 3. Denoise: 2 filters -> inspect nodes -> patch ONLY 2nd filter window while preserving 1st filter.
        from bandscope.processing.denoise_config import SG_METHOD_NAME
        init_nodes = [
            {"label": "高斯平滑", "params": {"sigma": 1.2}, "enabled": True},
            {"label": SG_METHOD_NAME, "params": {"window_length": 5, "polyorder": 2}, "enabled": True},
        ]
        applied = self.ar.execute_tool("builtin.denoise.apply_pipeline", {"nodes": init_nodes, "apply": False})
        self.assertTrue(applied["ok"], applied)
        state1 = self.ar.execute_tool("builtin.denoise.pipeline_state", {})
        self.assertTrue(state1["ok"], state1)
        self.assertEqual(len(state1["nodes"]), 2)
        patched = self.ar.execute_tool("builtin.denoise.update_node", {
            "index": 1, "params": {"window_length": 9}, "apply": False,
        })
        self.assertTrue(patched["ok"], patched)
        nodes_after = patched["nodes"]
        self.assertEqual(len(nodes_after), 2)
        self.assertEqual(nodes_after[0]["label"], "高斯平滑")
        self.assertAlmostEqual(nodes_after[0]["params"]["sigma"], 1.2)
        self.assertEqual(nodes_after[1]["params"]["window_length"], 9)
        self.assertEqual(nodes_after[1]["params"]["polyorder"], 2)

        # 4. Overlay two scan curves (slice_dos), verify axes & peaks, and export.
        rev_home = self.ar.execute_tool("describe_page", {"page_id": page_id})["revision"]
        scan1 = self.ar.execute_tool("measure", {
            "page_id": page_id, "revision": rev_home, "operation": "scan",
            "ranges": {"X": [0, 1], "Y": [0, 1], "E": [0, 2]},
        })
        scan2 = self.ar.execute_tool("measure", {
            "page_id": page_id, "revision": rev_home, "operation": "scan",
            "ranges": {"X": [1, 2], "Y": [1, 2], "E": [0, 2]},
        })
        self.assertTrue(scan1["ok"] and scan2["ok"], (scan1, scan2))
        c1 = self.ar.execute_tool("commit_result", {
            "page_id": page_id, "result_id": scan1["result_id"], "revision": rev_home,
            "artifact": "slice_dos", "criterion": "scan box 1", "request_id": "scan-commit-1",
        })
        c2 = self.ar.execute_tool("commit_result", {
            "page_id": page_id, "result_id": scan2["result_id"], "revision": rev_home,
            "artifact": "slice_dos", "criterion": "scan box 2", "request_id": "scan-commit-2",
        })
        self.assertTrue(c1["ok"] and c2["ok"], (c1, c2))
        cmp_res = self.ar.execute_tool("builtin.spectral_analysis:compare_curves", {
            "page_ids": [c1["result_page_id"], c2["result_page_id"]],
            "title": "Dual Scan Comparison",
        })
        self.assertTrue(cmp_res["ok"], cmp_res)
        self.assertEqual(cmp_res["curve_count"], 2)
        cmp_page_id = cmp_res["page_id"]
        desc_curves = self.ar.execute_tool("builtin.spectral_analysis:describe_curves", {"page_id": cmp_page_id})
        self.assertTrue(desc_curves["ok"], desc_curves)
        self.assertEqual(desc_curves["curve_count"], 2)
        for item in desc_curves["curves"]:
            self.assertIsNotNone(item["peak"])
            self.assertIsNotNone(item["x_range"])
        self.ar.set_authorization_level("always")
        exp = self.ar.execute_tool("export_1d", {
            "page_id": cmp_page_id, "fmt": "png", "filename": "dual_scan.png", "request_id": "exp-scan-1",
        })
        self.assertTrue(exp["ok"], exp)
        self.assertTrue((self.export_dir / "dual_scan.png").is_file())

    def test_stage3_duplicate_3d_page_and_switch_only_copy_to_xy_top_view(self):
        _, page_id, view_id = self.load_home_data()
        orig_before = self.ar.execute_tool("builtin.display_controls:get_view_state", {"view_id": view_id})
        self.assertTrue(orig_before["ok"], orig_before)
        orig_pose_before = dict(orig_before["camera_pose"])

        copied = self.ar.execute_tool("builtin.agent:copy_view", {
            "page_id": page_id, "open_view": True, "activate": False, "title": "三维俯视副本",
        })
        self.assertTrue(copied["ok"], copied)
        copy_page_id = str(copied["page_id"])
        copy_view_id = str(copied["view_id"])
        self.assertNotEqual(copy_page_id, page_id)
        self.assertNotEqual(copy_view_id, view_id)

        switched = self.ar.execute_tool("builtin.display_controls:set_camera_preset", {
            "view_id": copy_view_id, "preset": "xy",
        })
        self.assertTrue(switched["ok"], switched)
        self.assertAlmostEqual(switched["camera_pose"]["azimuth"], 0.0, places=2)
        self.assertGreater(switched["camera_pose"]["elevation"], 89.0)

        # Original 3D view camera pose MUST remain unchanged.
        orig_after = self.ar.execute_tool("builtin.display_controls:get_view_state", {"view_id": view_id})
        self.assertTrue(orig_after["ok"], orig_after)
        self.assertEqual(orig_after["camera_pose"], orig_pose_before)

        # Copy display style change also stays isolated from original page.
        styled = self.ar.execute_tool("builtin.display_controls:set_display_style", {
            "page_id": copy_page_id, "view_id": copy_view_id, "colormap": "viridis",
        })
        self.assertTrue(styled["ok"], styled)
        self.assertEqual(styled["colormap"], "viridis")
        orig_style_after = self.ar.execute_tool("builtin.display_controls:get_view_state", {"view_id": view_id})
        self.assertEqual(orig_style_after["colormap"], orig_before["colormap"])

    def test_agent_panel_owned_by_host_window_and_expand_preserves_state(self):
        from PyQt5 import QtWidgets

        host = QtWidgets.QMainWindow()
        self.addCleanup(host.close)
        btn = QtWidgets.QPushButton("Agent", host)
        host.setCentralWidget(btn)
        self.ar.register_host_widget(btn)
        panel = self.ar.open_panel()
        self.assertIsNotNone(panel)
        self.addCleanup(panel.close)
        self.assertIs(panel.parentWidget(), host)
        # Re-expanding via open_panel(parent=btn.window()) preserves parent and completes deferred raise cleanly.
        panel2 = self.ar.open_panel(parent=btn.window())
        self.assertIs(panel2, panel)
        for _ in range(4):
            self.app.processEvents()
        self.assertIs(panel.parentWidget(), host)
        self.assertTrue(panel.isVisible())


if __name__ == "__main__":
    unittest.main(verbosity=2)
