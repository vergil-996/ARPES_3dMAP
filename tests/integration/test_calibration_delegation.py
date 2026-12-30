"""2C 定标双源对照。宿主装配及隔离确认以外，作者和消费方只走公开契约。"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np
from PyQt5.QtWidgets import QApplication, QMessageBox

from bandscope.builtin.calibration.entry import CalibrationPlugin
from bandscope.builtin.calibration.solver_ui import _confirmation_dialog
from bandscope.builtin.canvas.entry import CanvasPlugin
from bandscope.builtin.crop_selection.entry import CropSelectionPlugin
from bandscope.builtin.data.entry import DataComputePlugin
from bandscope.builtin.display_controls.entry import DisplayControlsPlugin
from bandscope.builtin.shell.entry import ShellPlugin
from bandscope.builtin.workspace.entry import WorkspacePlugin
from bandscope.contracts.params import ParameterFieldSpec, ParameterSchema
from bandscope.contracts.plugin import BandScopePlugin, PluginManifestV2
from bandscope.contracts.services import EXT_CALIBRATION_SOLVERS, EXT_UI_SLOTS
from bandscope.kernel.lifecycle import KernelRuntime
from tests.support.view_recipe import synthetic_npz

LIST = "builtin.calibration:list_calibration_solvers"
PREVIEW = "builtin.calibration:preview_calibration"
REQUEST = "builtin.calibration:request_calibration_commit"
CANCEL = "builtin.calibration:cancel_calibration"
SOLVER = "lab_calib:translate"
SHIFT = {"X": 0.125, "Y": -0.25, "E": 0.0625}
BOX = [-0.6, 0.2, -0.5, 1., -0.25, 0.5]


class _Solver(BandScopePlugin):
    def activate(self, ctx):
        self.requests = []
        self.output = None

        def solve(request):
            self.requests.append(request)
            if any(axis.flags.writeable for axis in request["axes"].values()):
                raise AssertionError("求解器不应获得可写源坐标。")
            if self.output is not None:
                return self.output
            self.last_axes = {
                role: request["axes"][role] + SHIFT[role] for role in request["params"]["roles"]
            }
            return {"axes": self.last_axes, "units": {"X": "nm⁻¹"}, "evidence": {"method": "shift"}}

        ctx.extensions.register(
            EXT_CALIBRATION_SOLVERS, SOLVER, solve, accepts=">=1,<2",
            version="1.1", entry="translate", display_name="坐标平移",
            metadata={"schema": ParameterSchema(fields=(
                ParameterFieldSpec("roles", "定标轴", "choice", default="X",
                                   options=(("仅横轴", "X"), ("全部", "XYE"))),
            ))},
        )


class _Client(BandScopePlugin):
    def activate(self, ctx):
        self.shell = ctx.get_service("core.shell")
        self.workspace = ctx.get_service("core.workspace")
        self.data = ctx.get_service("core.data")
        self.crop = ctx.get_service("builtin.crop_selection.service")
        self.events = []
        for topic in ("data.source_loaded", "builtin.crop_selection.committed", "builtin.calibration.applied"):
            ctx.subscribe(topic, lambda payload, key=topic: self.events.append((key, dict(payload))))


class CalibrationDelegationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.kernel = KernelRuntime(data_root=root / "kernel", load_external_plugins=False)
        self.addCleanup(self.kernel.shutdown)
        self.kernel._register_kernel_services()
        for name, cls in (
            ("shell", ShellPlugin), ("data", DataComputePlugin), ("canvas", CanvasPlugin),
            ("workspace", WorkspacePlugin), ("display_controls", DisplayControlsPlugin),
            ("crop_selection", CropSelectionPlugin),
        ):
            self.kernel.activate_plugin_object(cls(), plugin_id="builtin." + name, version="2.0.0")
        self.host = CalibrationPlugin()
        self.host_ctx = self.kernel.activate_plugin_object(
            self.host, plugin_id="builtin.calibration", version="2.0.0"
        ).context
        self.solver = _Solver()
        self.kernel.activate_plugin_object(self.solver, plugin_id="lab_calib", version="1.0.0")
        self.client = _Client()
        ctx = self.kernel.activate_plugin_object(self.client, plugin_id="lab_consumer", version="1.0.0").context
        self.assertIsNone(ctx.get_service("core.agent", required=False))
        self.ws = self.client.workspace
        for i, name in enumerate(("a", "b")):
            path = root / f"{name}.npz"
            synthetic_npz(path, seed=i, descending=bool(i))
            source = self.command("builtin.data.load_source", path=str(path), activate=True, auto_open=False)
            self.assertTrue(source.ok, source)
            result = self.ws.create_page("builtin:home", source_id=source.source_id, open_view=True, activate=True)
            self.assertTrue(result.ok, result)
            setattr(self, name, result)
            added = self.client.crop.commit_selection_update(result.page_id, op="add", bounds=BOX)
            self.assertTrue(added["ok"], added)
        self.client.events.clear()
        self.prompts = []
        self.host.runtime.confirm_calibration = self.approve

    def approve(self, preview):
        self.prompts.append(preview)
        return True

    def command(self, name, **kwargs):
        receipt = self.client.shell.execute_command(name, **kwargs)
        self.assertTrue(receipt.ok, receipt)
        return receipt.result

    def preview(self, roles="X"):
        result = self.command(PREVIEW, solver_id=SOLVER, source_id=self.b.source_id,
                              page_id=self.b.page_id, params={"roles": roles})
        self.assertTrue(result["ok"], result)
        self.assertFalse(result["committed"])
        self.assertEqual(result["status"], "preview")
        self.assertEqual(result["solver_id"], SOLVER)
        self.assertEqual(result["version"], "1.1")
        self.assertEqual(result["provider_plugin_id"], "lab_calib")
        self.assertEqual(result["params"], {"roles": roles})
        self.assertEqual(result["evidence"], {"method": "shift"})
        self.assertEqual(set(result["changes"]), set(roles))
        self.assertEqual([r["page_id"] for r in result["affected_pages"]], [self.b.page_id])
        return result

    def state(self, page):
        crop = self.client.crop.get_selection_snapshot(page.page_id)
        snapshot = self.client.data.capture_view_data(
            page_id=page.page_id, scope="source_raw", include_source_transforms=False,
        )
        self.assertEqual(snapshot.source_id, page.source_id)
        record = next(s for s in self.ws.list_sources() if s.source_id == page.source_id)
        self.assertEqual(record.data_generation, snapshot.data_generation)
        return dict(generation=snapshot.data_generation, raw=snapshot.array.tobytes(),
                    axes={a.role: np.asarray(a.values).tolist() for a in snapshot.axes},
                    units={a.role: a.unit for a in snapshot.axes}, bounds=crop["bounds"], rev=crop["revision"])

    def both(self):
        return self.state(self.a), self.state(self.b), list(self.client.events)

    def check_once(self, before, roles):
        a0, b0, _ = before
        a1, b1, events = self.both()
        self.assertEqual(a1, a0)
        self.assertEqual(b1["raw"], b0["raw"])
        self.assertGreater(b1["generation"], b0["generation"])
        self.assertEqual(b1["rev"], b0["rev"] + 1)
        self.assertEqual(b1["units"], {**b0["units"], "X": "nm⁻¹"})
        for role, values in b0["axes"].items():
            shift = SHIFT[role] if role in roles else 0
            np.testing.assert_allclose(b1["axes"][role], np.asarray(values) + shift, atol=1e-7)
        offsets = [SHIFT[r] if r in roles else 0 for r in "XYE" for _ in range(2)]
        np.testing.assert_allclose(b1["bounds"], np.asarray(b0["bounds"]) + offsets, atol=1e-7)
        self.assertEqual(len(events), 3, events)
        by_topic = dict(events)
        self.assertEqual(by_topic["data.source_loaded"]["source_id"], self.b.source_id)
        self.assertEqual(by_topic["builtin.calibration.applied"]["data_generation"], b1["generation"])
        change = by_topic["builtin.crop_selection.committed"]
        self.assertEqual((change["page_id"], change["revision"]), (self.b.page_id, b1["rev"]))

    def test_public_single_full_background_focus_and_replay(self):
        listing = self.command(LIST)
        self.assertEqual([s["solver_id"] for s in listing["solvers"]], [SOLVER])
        self.assertEqual(listing["solvers"][0]["params_schema"]["properties"]["roles"]["default"], "X")
        for roles in ("X", "XYE"):
            with self.subTest(roles=roles):
                self.client.events.clear()
                if roles == "XYE":
                    self.assertTrue(self.ws.switch_source(self.a.source_id).ok)
                before = self.both()
                candidate = self.preview(roles)
                self.assertEqual(self.both(), before)
                self.assertEqual(candidate["expected_generation"], before[1]["generation"])
                self.assertEqual(self.solver.requests[-1]["data_generation"], before[1]["generation"])
                self.assertEqual(self.solver.requests[-1]["source_id"], self.b.source_id)
                self.assertEqual(candidate["changes"]["X"]["new_unit"], "nm⁻¹")
                # 求解器保留的数组和消费方预览都不能改写宿主待提交内容。
                self.solver.last_axes["X"][:] = -1000.
                candidate["evidence"]["method"] = "forged"
                self.assertTrue(self.ws.switch_source(self.a.source_id).ok)
                result = self.command(REQUEST, candidate_id=candidate["candidate_id"])
                self.assertTrue(result["ok"], result)
                self.assertTrue(result["committed"])
                self.assertEqual(result["source_id"], self.b.source_id)
                self.assertEqual(result["remapped_pages"], [self.b.page_id])
                self.assertEqual(self.ws.active_source_id(), self.a.source_id)
                self.assertEqual(self.prompts[-1]["evidence"]["method"], "shift")
                self.check_once(before, roles)
                after = self.both()
                replay = self.command(REQUEST, candidate_id=candidate["candidate_id"])
                self.assertEqual(replay["code"], "revision_conflict")
                self.assertEqual(self.both(), after)
        self.assertEqual(len(self.prompts), 2)
        self.assertEqual(len(self.solver.requests), 2)

    def test_pending_cancel_decline_and_forbidden_confirmation(self):
        before = self.both()
        key = self.preview()["candidate_id"]
        for extra in ({"confirmed": True}, {"confirm_calibration": self.approve},
                      {"source_id": self.a.source_id}, {"page_id": self.a.page_id}):
            self.assertFalse(self.command(REQUEST, candidate_id=key, **extra)["ok"])
        self.assertFalse(self.prompts)
        self.host.runtime.confirm_calibration = lambda _: None
        self.assertEqual(self.command(REQUEST, candidate_id=key)["status"], "pending_confirmation")
        self.assertEqual(self.command(CANCEL, candidate_id=key)["status"], "cancelled")
        self.assertFalse(self.command(REQUEST, candidate_id=key)["ok"])
        key = self.preview()["candidate_id"]
        self.host.runtime.confirm_calibration = lambda _: False
        self.assertEqual(self.command(REQUEST, candidate_id=key)["code"], "cancelled")
        self.host.runtime.confirm_calibration = self.approve
        self.assertFalse(self.command(REQUEST, candidate_id=key)["ok"])
        self.assertEqual(self.both(), before)

    def test_host_confirmation_shows_source_units_impact_and_defaults_to_cancel(self):
        before = self.both()
        preview = self.preview("XYE")
        box, approve = _confirmation_dialog(None, preview)
        self.addCleanup(box.deleteLater)
        self.assertIn(preview["source_name"], box.text())
        self.assertEqual(box.buttonRole(approve), QMessageBox.AcceptRole)
        self.assertEqual(box.buttonRole(box.defaultButton()), QMessageBox.RejectRole)
        self.assertIs(box.defaultButton(), box.escapeButton())
        for text in ("X 轴", "Y 轴", "E 轴", "nm⁻¹", "最大变化", "1 个页面", SOLVER, "shift"):
            self.assertIn(text, box.informativeText())
        self.assertIn(self.b.page_id, box.detailedText())
        self.assertNotIn(self.a.page_id, box.detailedText())
        self.assertTrue(self.command(CANCEL, candidate_id=preview["candidate_id"])["ok"])
        self.assertEqual(self.both(), before)

    def test_invalid_target_parameters_and_output(self):
        before = self.both()
        for args in ({"source_id": "missing"}, {"page_id": ""}, {"page_id": "missing"},
                     {"source_id": self.b.source_id, "page_id": self.a.page_id},
                     {"params": {"roles": "unknown"}}, {"params": []}):
            self.assertFalse(self.command(PREVIEW, solver_id=SOLVER, **args)["ok"])
        self.assertFalse(self.solver.requests)
        for axes in ({"X": [1., 2.]}, {"X": np.zeros((2, 3))}, {"Y": [np.nan] * 7},
                     {"X": np.ones(6, dtype=complex)}, {"X": [1.] * 6, "Q": [1.]}, {}):
            self.solver.output = {"axes": axes}
            res = self.command(PREVIEW, solver_id=SOLVER)
            self.assertEqual(res["code"], "output_validation_failed", res)
            self.assertNotIn("candidate_id", res)
        self.assertEqual(self.both(), before)

    def test_background_stale_and_target_changed_during_confirmation(self):
        self.ws.switch_source(self.a.source_id)
        key = self.preview()["candidate_id"]
        b = self.state(self.b)
        direct = self.command("builtin.data.apply_calibration", source_id=self.b.source_id,
                              x=(np.asarray(b["axes"]["X"]) + .375).tolist(),
                              expected_data_generation=b["generation"])
        self.assertTrue(direct.ok, direct)
        before = self.both()
        self.assertEqual(self.command(REQUEST, candidate_id=key)["code"], "revision_conflict")
        self.assertFalse(self.prompts)
        self.assertEqual(self.both(), before)
        self.client.events.clear()
        key = self.preview()["candidate_id"]

        def edit_selection(_):
            result = self.client.crop.commit_selection_update(self.b.page_id, op="clear")
            self.assertTrue(result["ok"], result)
            return True

        self.host.runtime.confirm_calibration = edit_selection
        self.assertEqual(self.command(REQUEST, candidate_id=key)["code"], "revision_conflict")
        self.assertEqual(self.state(self.b)["axes"], before[1]["axes"])
        self.assertEqual(self.state(self.a), before[0])
        self.assertEqual([name for name, _ in self.client.events], ["builtin.crop_selection.committed"])
        key = self.preview()["candidate_id"]
        self.ws.update_page_params(self.b.page_id, {"frame_index": 1}, recompute=False)
        self.assertEqual(self.command(REQUEST, candidate_id=key)["code"], "revision_conflict")

    def test_replacement_and_cancel_during_confirmation(self):
        before = self.both()
        key = self.preview()["candidate_id"]
        self.kernel.deactivate_plugin("lab_calib")
        self.kernel.activate_plugin_object(_Solver(), plugin_id="lab_calib", version="1.0.0")
        self.assertEqual(self.command(REQUEST, candidate_id=key)["code"], "stale_instance")
        self.assertFalse(self.prompts)
        key = self.preview()["candidate_id"]

        def cancel(_):
            self.assertEqual(self.command(REQUEST, candidate_id=key)["code"], "task_busy")
            self.assertTrue(self.command(CANCEL, candidate_id=key)["ok"])
            return True

        self.host.runtime.confirm_calibration = cancel
        self.assertEqual(self.command(REQUEST, candidate_id=key)["code"], "cancelled")
        self.assertEqual(self.both(), before)

    def test_real_canvas_action_binds_hit_page_before_focus_change(self):
        canvas = self.kernel.active_instance("builtin.canvas").context
        slot, = [s for s in canvas.contributions(EXT_UI_SLOTS) if s.item_id == "builtin.calibration:solver"]
        hit = {"page_id": self.b.page_id, "view_id": self.b.view_id}
        canvas.publish("builtin.canvas.context_menu_requested", hit)
        action = slot.action_factory(self.host_ctx)
        canvas.publish("builtin.canvas.context_menu_closed", hit)
        self.ws.switch_source(self.a.source_id)
        before = self.both()
        option, = action.menu().actions()
        self.assertEqual(option.property("solver_id"), SOLVER)
        with patch("bandscope.builtin.calibration.solver_ui.edit_parameters", return_value={"roles": "X"}):
            option.trigger()
        self.assertEqual(len(self.prompts), 1)
        self.check_once(before, "X")

    def test_authorized_scope_origin_binding_and_revoke_during_prompt(self):
        # 这里仅控制宿主授权上下文，真实 Agent 和 MCP 分派在 4D 交叉验证。
        access = self.kernel.action_access
        before = self.both()
        with access.invocation("external", caller_id="c1", session_id="s1"):
            self.assertEqual(self.command(LIST)["solvers"], [])
            self.assertFalse(self.command(PREVIEW, solver_id=SOLVER, source_id=self.b.source_id)["ok"])
        self.assertFalse(self.solver.requests)
        self.kernel.deactivate_plugin("lab_calib")
        manifest = PluginManifestV2(
            id="lab_calib", name="Lab", version="1.0.0", entry_point="entry:Plugin",
            requires_app=">=2.3.0,<3.0.0", action_access_version=1, action_access={SOLVER: "external"},
        )
        self.kernel.activate_plugin_object(_Solver(), plugin_id="lab_calib", version="1.0.0", manifest=manifest)
        with access.invocation("external", caller_id="c1", session_id="s1"):
            self.assertEqual(self.command(PREVIEW, solver_id=SOLVER)["code"], "invalid_params")
            key = self.preview()["candidate_id"]
            self.assertEqual(self.command(REQUEST, candidate_id=key)["code"], "invalid_params")
        for channel, caller, session in (("internal", "c1", "s1"), ("external", "c2", "s1"),
                                        ("external", "c1", "s2")):
            with access.invocation(channel, caller_id=caller, session_id=session):
                self.assertEqual(self.command(REQUEST, candidate_id=key, page_id=self.b.page_id)["code"],
                                 "not_authorized")
        self.assertFalse(self.prompts)

        def revoke(_):
            access.restrict("lab_calib", SOLVER, "manual")
            return True

        self.host.runtime.confirm_calibration = revoke
        with access.invocation("external", caller_id="c1", session_id="s1"):
            response = self.command(REQUEST, candidate_id=key, source_id=self.b.source_id)
            self.assertEqual(response["code"], "stale_instance", response)
        self.assertEqual(self.both(), before)
