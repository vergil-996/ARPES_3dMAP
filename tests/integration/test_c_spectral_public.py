"""2B：不启用 Agent，独立算法和使用方只通过公开契约完成能谱分析。"""
from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path

import numpy as np
from PyQt5.QtWidgets import QAction, QApplication, QMenu

from bandscope.builtin.canvas.entry import CanvasPlugin
from bandscope.builtin.crop_selection.entry import CropSelectionPlugin
from bandscope.builtin.data.entry import DataComputePlugin
from bandscope.builtin.display_controls.entry import DisplayControlsPlugin
from bandscope.builtin.export.entry import ExportPlugin
from bandscope.builtin.persistence.entry import PersistencePlugin
from bandscope.builtin.shell.entry import ShellPlugin
from bandscope.builtin.spectral_analysis.entry import SpectralAnalysisPlugin
from bandscope.builtin.workspace.entry import WorkspacePlugin
from bandscope.contracts.data import SpectralAnalysisRequest
from bandscope.contracts.params import ParameterFieldSpec, ParameterSchema
from bandscope.contracts.plugin import BandScopePlugin
from bandscope.contracts.services import EXT_AGENT_TOOLS, EXT_SPECTRAL_ANALYSES, EXT_UI_SLOTS
from bandscope.kernel.lifecycle import KernelRuntime


SPECTRAL = "builtin.spectral_analysis:"
MEAN = "lab_window:mean"
DOUBLE = "lab_curve:double"
ENERGY = np.arange(-6, 1, dtype=float)


class _WindowAnalysis(BandScopePlugin):
    def activate(self, ctx):
        self.calls = []

        def mean(req: SpectralAnalysisRequest):
            if not isinstance(req, SpectralAnalysisRequest):
                raise TypeError("external analysis must receive the public request type")
            self.calls.append(req.page_id)
            x, _, energy = req.snapshot.axes
            low, high = req.selection["bounds"][:2]
            selected = req.snapshot.array[(x.values >= low) & (x.values <= high)]
            return {
                "x": energy.values, "x_axis_key": "E", "x_label": "Energy", "x_unit": energy.unit,
                "y": selected.mean(axis=(0, 1)) * req.params["scale"],
                "y_label": "Mean", "y_unit": "counts",
            }

        ctx.extensions.register(
            EXT_SPECTRAL_ANALYSES, MEAN, mean, entry="mean", accepts=">=1,<2",
            display_name="选定动量窗口的平均谱",
            metadata={
                "required_data_kinds": ["3d"], "required_axes": ["x", "e"],
                "requires_selection": True, "result_kind": "curve",
                "schema": ParameterSchema(fields=(
                    ParameterFieldSpec(key="scale", label="倍数", kind="float", default=1.,
                                       min_value=0.1, max_value=100.),
                )),
            },
        )


class _CurveClient(BandScopePlugin):
    def activate(self, ctx):
        self.ctx = ctx
        self.shell = ctx.get_service("core.shell")
        self.ws = ctx.get_service("core.workspace")
        self.data = ctx.get_service("core.data")
        self.export = ctx.get_service("core.export")
        self.persist = ctx.get_service("core.persistence")
        self.crop = ctx.get_service("builtin.crop_selection.service")
        self.calls = []

        def double(req):
            self.calls.append(req.page_id)
            x, y = req.snapshot.axes
            return {"x": x.values, "x_label": "Energy", "x_unit": x.unit,
                    "y": req.snapshot.array * 2, "y_label": "Double", "y_unit": y.unit}

        ctx.extensions.register(
            EXT_SPECTRAL_ANALYSES, DOUBLE, double, entry="double", accepts=">=1,<2",
            display_name="曲线加倍", metadata={"required_data_kinds": ["1d"], "result_kind": "curve"},
        )


class PublicSpectralTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        kernel = KernelRuntime(data_root=self.root / "kernel", load_external_plugins=False)
        self.addCleanup(kernel.shutdown)
        kernel._register_kernel_services()
        for name, provider in (
            ("shell", ShellPlugin), ("data", DataComputePlugin), ("canvas", CanvasPlugin),
            ("workspace", WorkspacePlugin), ("display_controls", DisplayControlsPlugin),
            ("crop_selection", CropSelectionPlugin), ("spectral_analysis", SpectralAnalysisPlugin),
            ("export", ExportPlugin), ("persistence", PersistencePlugin),
        ):
            kernel.activate_plugin_object(provider(), plugin_id="builtin." + name, version="2.0.0")
        self.canvas_ctx = kernel.active_instance("builtin.canvas").context
        self.menu_ctx = kernel.active_instance("builtin.spectral_analysis").context
        self.author = _WindowAnalysis()
        self.client = _CurveClient()
        kernel.activate_plugin_object(self.author, plugin_id="lab_window", version="1.0.0")
        kernel.activate_plugin_object(self.client, plugin_id="lab_curve", version="1.0.0")
        self.ws = self.client.ws
        self.assertIsNone(self.client.ctx.get_service("core.agent", required=False))

    def command(self, name, **kwargs):
        receipt = self.client.shell.execute_command(name, **kwargs)
        self.assertTrue(receipt.ok, receipt)
        return receipt.result

    def available(self, page_id):
        result = self.command(SPECTRAL + "discover_external_analyses", page_id=page_id)
        self.assertTrue(result["ok"], result)
        return {item["analysis_id"]: item["available"] for item in result["analyses"]}

    def terminal(self, submitted):
        self.assertTrue(submitted["ok"], submitted)
        task_id = submitted["task_id"]
        self.assertTrue(task_id)
        deadline = time.monotonic() + 5
        while True:
            self.app.processEvents()
            result = self.command(SPECTRAL + "get_analysis_task", task_id=task_id)
            self.assertEqual(result["task_id"], task_id)
            if result["state"] in ("succeeded", "failed", "cancelled"):
                return result
            self.assertLess(time.monotonic(), deadline, result)
            time.sleep(0.005)

    def finish(self, submitted):
        result = self.terminal(submitted)
        self.assertEqual(result["state"], "succeeded", result)
        self.assertTrue(result["ok"], result)
        return result["page_id"]

    def start(self, analysis_id, page_id, **params):
        return self.command(SPECTRAL + "run_external_analysis", analysis_id=analysis_id,
                            page_id=page_id, params=params, open_view=False, activate=False)

    def recompute(self, page_id, mode, **params):
        return self.command(SPECTRAL + "recompute_external_analysis", result_page_id=page_id,
                            params_override=params, mode=mode)

    def check_curve(self, pid, parent, expected):
        self.assertEqual(self.ws.get_page(pid).parent_page_id, parent)
        snap = self.client.data.capture_view_data(page_id=pid, scope="page_raw")
        self.assertEqual(snap.page_id, pid)
        self.assertEqual(snap.source_id, self.ws.get_page(parent).source_id or "")
        self.assertEqual([axis.unit for axis in snap.axes], ["eV", "counts"])
        np.testing.assert_array_equal(snap.axes[0].values, ENERGY)
        np.testing.assert_array_equal(snap.array, expected)

    def test_external_tools_bind_registered_commands_without_enabling_agent(self):
        commands = {item["command_id"] for item in self.client.shell.list_commands()}
        tools = {item.command_id: item for item in self.client.ctx.contributions(EXT_AGENT_TOOLS)}
        for name in ("discover_external_analyses", "run_external_analysis", "recompute_external_analysis",
                     "get_analysis_task", "cancel_analysis_task"):
            command = SPECTRAL + name
            self.assertIn(command, commands)
            self.assertEqual(tools[command].tool_id, "builtin.spectral_analysis." + name)
            self.assertIsNone(tools[command].handler)
        self.assertFalse(self.start(DOUBLE, "nonexistent")["ok"])
        self.assertFalse(self.command(SPECTRAL + "get_analysis_task", task_id="not-created")["ok"])

    def test_missing_or_changed_original_never_silently_uses_new_input(self):
        path = self.root / "attached.npz"
        np.savez(path, data=np.ones((3, 4, 7)), energy=ENERGY, E_unit=["eV"])
        loaded = self.command("builtin.data.load_source", path=str(path), activate=True, auto_open=False)
        original = {"x_data": ENERGY.tolist(), "x_unit": "eV", "y_unit": "counts", "y_data": [2] * 7}
        parent = self.ws.create_page("builtin:generic_curve", source_id=loaded.source_id,
                                     params={"base_curve": original}, open_view=False)
        pid = self.finish(self.start(DOUBLE, parent.page_id))
        self.check_curve(pid, parent.page_id, [4] * 7)
        update = self.ws.update_page_params(parent.page_id, {"base_curve": dict(original, y_data=[8] * 7)})
        self.assertTrue(update.ok, update)
        refused = self.terminal(self.recompute(pid, "original"))
        self.assertEqual(refused["state"], "failed")
        self.assertEqual(self.client.calls, [parent.page_id])
        self.check_curve(pid, parent.page_id, [4] * 7)
        self.assertEqual(self.finish(self.recompute(pid, "current")), pid)
        self.check_curve(pid, parent.page_id, [16] * 7)
        record = dict(self.ws.get_page(pid).provenance["params"]["external_analysis"])
        record.pop("selection")
        self.assertTrue(self.ws.update_page_params(pid, {"external_analysis": record}).ok)
        self.assertFalse(self.recompute(pid, "original")["ok"])
        self.assertFalse(self.recompute(pid, "unknown")["ok"])
        self.assertEqual(self.client.calls, [parent.page_id, parent.page_id])

    def test_sourceless_curve_menu_and_command(self):
        original = self.ws.create_page("builtin:generic_curve", params={"base_curve": {
            "x_data": ENERGY.tolist(), "x_unit": "eV", "x_axis_key": "E",
            "y_data": [3, 2, 1, 0, 1, 2, 3], "y_unit": "counts",
        }}, open_view=True, activate=True)
        self.assertTrue(original.ok, original)
        pid = original.page_id
        self.assertIsNone(self.ws.get_page(pid).source_id)
        self.assertTrue(self.available(pid)[DOUBLE])
        by_command = self.finish(self.start(DOUBLE, pid))
        expected = [6, 4, 2, 0, 2, 4, 6]
        self.check_curve(by_command, pid, expected)

        # 模拟画布按命中页面挂载贡献，直接触发真实 QAction，无需启动主窗口。
        before = {p.page_id for p in self.ws.list_pages()}
        slot, = [c for c in self.canvas_ctx.contributions(EXT_UI_SLOTS)
                 if c.slot_id == "canvas.context_menu" and c.item_id == SPECTRAL + "external_analyses"]
        hit = {"page_id": pid, "view_id": original.view_id}
        self.canvas_ctx.publish("builtin.canvas.context_menu_requested", hit)
        try:
            action = slot.action_factory(self.menu_ctx)
            self.assertIsInstance(action, QAction)
            self.assertIsInstance(action.menu(), QMenu)
            double, = [a for a in action.menu().actions() if a.property("analysis_id") == DOUBLE]
            self.assertTrue(double.isEnabled())
            double.trigger()
        finally:
            self.canvas_ctx.publish("builtin.canvas.context_menu_closed", hit)
        created = []
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            self.app.processEvents()
            created = [p.page_id for p in self.ws.list_pages() if p.page_id not in before]
            if created:
                break
            time.sleep(0.005)
        self.assertEqual(len(created), 1)
        self.check_curve(created[0], pid, expected)
        self.assertEqual(self.client.calls, [pid, pid])

    def test_selected_volume_validation_downstream_export_and_reopen(self):
        path = self.root / "two_windows.npz"
        volume = np.full((6, 5, 7), 2., dtype=np.float32)
        volume[3:] = 5.
        np.savez(path, data=volume, kx=[-3., -2., -1., 1., 2., 3.], ky=np.arange(-2., 3.),
                 energy=ENERGY, E_unit=["eV"])
        loaded = self.command("builtin.data.load_source", path=str(path), activate=True, auto_open=False)
        self.assertTrue(loaded.ok, loaded)
        root = self.ws.create_page("builtin:home", source_id=loaded.source_id)
        self.assertTrue(root.ok, root)
        # 保留源根页，以便恢复后删除原分析的父页。
        home = self.ws.create_page("builtin:home", source_id=loaded.source_id,
                                   parent_page_id=root.page_id, open_view=True, activate=True)
        self.assertTrue(home.ok, home)
        parent = home.page_id
        self.assertFalse(self.available(parent)[MEAN])
        box = self.client.crop.commit_selection_update(parent, op="add", bounds=[-3, -1, -2, 2, -6, 0])
        self.assertTrue(box["ok"], box)
        self.assertTrue(self.available(parent)[MEAN])
        before = {p.page_id for p in self.ws.list_pages()}
        bad = self.start(MEAN, parent, scale=200)
        self.assertFalse(bad["ok"], bad)
        self.assertEqual(bad["code"], "invalid_params")
        self.assertEqual({p.page_id for p in self.ws.list_pages()}, before)
        self.assertEqual(self.author.calls, [])

        pid = self.finish(self.start(MEAN, parent, scale=3))
        bad = self.recompute(pid, "original", scale=200)
        self.assertFalse(bad["ok"], bad)
        self.assertEqual(bad["code"], "invalid_params")
        self.assertEqual(self.author.calls, [parent])
        self.check_curve(pid, parent, [6] * 7)
        target = self.root / "mean.npz"
        exported = self.client.export.export_page(pid, "npz", str(target))
        self.assertTrue(exported.ok, exported)
        with np.load(target, allow_pickle=False) as payload:
            np.testing.assert_array_equal(payload["intensity"], [6] * 7)
            for key, value in (("x_unit", "eV"), ("y_unit", "counts"),
                               ("page_id", pid), ("source_id", loaded.source_id)):
                self.assertEqual(payload[key].item(), value)
        twice = self.finish(self.start(DOUBLE, pid))
        self.check_curve(twice, pid, [12] * 7)
        self.assertEqual(self.client.calls, [pid])

        recipe = str(self.root / "mean.bsview.json")
        saved = self.command("builtin.persistence:save_recipe", target_path=recipe, page_id=pid)
        self.assertTrue(saved.ok, saved)
        changed = self.client.crop.commit_selection_update(
            parent, op="update", selection_id=box["selection_id"], expected_revision=box["revision"],
            bounds=[1, 3, -2, 2, -6, 0],
        )
        self.assertTrue(changed["ok"], changed)
        for mode, expected in (("original", 8), ("current", 20)):
            self.assertEqual(self.finish(self.recompute(pid, mode, scale=4)), pid)
            self.check_curve(pid, parent, [expected] * 7)

        before = {p.page_id for p in self.ws.list_pages()}
        restored = self.client.persist.load_recipe(recipe)
        self.assertTrue(restored.ok, restored)
        new, = [p for p in self.ws.list_pages()
                if p.page_id not in before and p.page_kind == "builtin:generic_curve"]
        self.assertNotIn(new.parent_page_id, before)
        self.assertTrue(self.ws.delete_page(parent).ok)
        self.assertIsNone(self.ws.get_page(parent))
        self.assertIsNotNone(self.ws.get_page(new.parent_page_id))
        self.check_curve(new.page_id, new.parent_page_id, [6] * 7)
        self.assertEqual(self.finish(self.recompute(new.page_id, "original", scale=5)), new.page_id)
        self.assertEqual(self.author.calls[-1], new.parent_page_id)
        self.check_curve(new.page_id, new.parent_page_id, [10] * 7)
