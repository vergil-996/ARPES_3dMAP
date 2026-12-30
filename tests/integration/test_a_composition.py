"""3B — 两个独立安装包通过普通插件入口组合采样、预处理和谱线分析。"""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
import time
import unittest

import numpy as np
from PyQt5.QtWidgets import QApplication

from bandscope.builtin.canvas.entry import CanvasPlugin
from bandscope.builtin.crop_selection.entry import CropSelectionPlugin
from bandscope.builtin.data.entry import DataComputePlugin
from bandscope.builtin.denoise.entry import DenoisePlugin
from bandscope.builtin.display_controls.entry import DisplayControlsPlugin
from bandscope.builtin.shell.entry import ShellPlugin
from bandscope.builtin.slicing.entry import SlicingPlugin
from bandscope.builtin.spectral_analysis.entry import SpectralAnalysisPlugin
from bandscope.builtin.workspace.entry import WorkspacePlugin
from bandscope.contracts.errors import ContributionNotFoundError
from bandscope.contracts.plugin import BandScopePlugin
from bandscope.contracts.services import EXT_DENOISE_METHODS, EXT_PATH_SAMPLERS, EXT_SPECTRAL_ANALYSES
from bandscope.kernel.lifecycle import KernelRuntime
from bandscope.kernel.packaging import build_package


TRACK = "lab_track:weighted"
ALT = "lab_spectrum:nearest"
SUBTRACT = "lab_spectrum:subtract"
MEAN = "lab_spectrum:mean"
CHANGE = "lab_track:change"
ENERGY = np.array([-4., -2., -1., -.5, 0.])
SPECTRAL = "builtin.spectral_analysis:"

# 隔离工程的入口只导入公共契约和 NumPy，不共享测试进程中的算法对象。
TRACK_ENTRY = """
import numpy as np
from bandscope.contracts.plugin import BandScopePlugin

def weighted(req):
    assert not req.volume.flags.writeable
    assert not req.coords["E"].flags.writeable
    assert req.thickness == .2
    assert req.nodes == ((-1., 0., "L"), (1., 0., "R"))
    # 沿 Y=0 的路径，中央层权重为 2，两侧层各为 1。
    y = np.argmin(abs(req.coords["Y"] - req.nodes[0][1]))
    line = req.volume[:, y-1:y+2, :]
    weights = np.array([1., 2., 1.]) / 4.
    values = np.einsum("ijk,j->ik", line, weights) * req.params["gain"]
    return {"k_coords": req.coords["X"] - req.coords["X"][0],
            "energy_coords": req.coords["E"], "intensity": values}

def change(req):
    energy, signal = req.snapshot.axes
    assert energy.unit == "eV" and signal.unit == "counts"
    values = req.snapshot.array
    return {"x": energy.values, "x_axis_key": "E", "x_unit": energy.unit,
            "y": values - values[0], "y_label": "Change", "y_unit": signal.unit}

class Plugin(BandScopePlugin):
    def activate(self, ctx):
        ctx.extensions.register("ext.path_samplers", "lab_track:weighted", weighted,
                                entry="weighted", version="1.0", accepts=">=1,<2")
        ctx.extensions.register("ext.spectral_analyses", "lab_track:change", change,
                                entry="change", version="1.0", accepts=">=1,<2",
                                metadata={"required_data_kinds": ["1d"], "result_kind": "curve"})
"""

SPECTRUM_ENTRY = """
import numpy as np
from bandscope.contracts.params import ParameterFieldSpec, ParameterSchema
from bandscope.contracts.plugin import BandScopePlugin

def nearest(req):
    y = np.argmin(abs(req.coords["Y"] - req.nodes[0][1]))
    return {"k_coords": req.coords["X"] - req.coords["X"][0],
            "intensity": req.volume[:, y, :]}

def subtract(req):
    assert req.array.ndim == 2 and not req.array.flags.writeable
    return req.array - req.params["offset"]

def mean(req):
    snap = req.snapshot
    assert not snap.array.flags.writeable
    assert snap.metadata["page_denoise_applied_id"] == req.page_id
    k, energy = snap.axes
    assert k.role == "K" and energy.role == "E"
    k_axis = tuple(snap.metadata["array_axis_order"]).index(0)
    return {"x": energy.values, "x_axis_key": "E", "x_unit": energy.unit,
            "y": snap.array.mean(axis=k_axis), "y_label": "Mean", "y_unit": "counts"}

class Plugin(BandScopePlugin):
    def activate(self, ctx):
        ctx.extensions.register("ext.path_samplers", "lab_spectrum:nearest", nearest,
                                entry="nearest", version="1.0", accepts=">=1,<2")
        schema = ParameterSchema(fields=(ParameterFieldSpec(
            key="offset", label="Offset", kind="float", default=0.),))
        ctx.extensions.register("ext.denoise_methods", "lab_spectrum:subtract", subtract,
                                entry="subtract", version="1.0", accepts=">=1,<2",
                                applicable_dims=("2d",), metadata={"schema": schema})
        ctx.extensions.register("ext.spectral_analyses", "lab_spectrum:mean", mean,
                                entry="mean", version="1.0", accepts=">=1,<2",
                                metadata={"required_data_kinds": ["2d"], "result_kind": "curve",
                                          "required_axes": ["k", "e"], "required_units": {"e": "eV"}})
"""


class _Client(BandScopePlugin):
    """单独的普通调用方，不用内核或随附运行时获取业务对象。"""

    def activate(self, ctx):
        self.ctx = ctx
        self.shell = ctx.get_service("core.shell")
        self.ws = ctx.get_service("core.workspace")
        self.data = ctx.get_service("core.data")
        self.pipeline = ctx.get_service("builtin.denoise.pipeline")


class CompositionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        kernel = KernelRuntime(data_root=self.root / "host", load_external_plugins=False)
        self.addCleanup(kernel.shutdown)
        kernel._register_kernel_services()
        for name, provider in (
            ("shell", ShellPlugin), ("data", DataComputePlugin), ("canvas", CanvasPlugin),
            ("workspace", WorkspacePlugin), ("display_controls", DisplayControlsPlugin),
            ("crop_selection", CropSelectionPlugin), ("denoise", DenoisePlugin),
            ("slicing", SlicingPlugin), ("spectral_analysis", SpectralAnalysisPlugin),
        ):
            kernel.activate_plugin_object(provider(), plugin_id="builtin." + name, version="2.0.0")
        self.admin = kernel.plugin_manager()
        self.install("lab_track", TRACK_ENTRY, [(EXT_PATH_SAMPLERS, TRACK), (EXT_SPECTRAL_ANALYSES, CHANGE)])
        self.install("lab_spectrum", SPECTRUM_ENTRY, [
            (EXT_PATH_SAMPLERS, ALT), (EXT_DENOISE_METHODS, SUBTRACT), (EXT_SPECTRAL_ANALYSES, MEAN),
        ])
        self.client = _Client()
        kernel.activate_plugin_object(self.client, plugin_id="lab_observer", version="1.0.0")
        self.assertIsNone(self.client.ctx.get_service("core.agent", required=False))
        self.ext = self.client.ctx.extensions
        self.ws = self.client.ws
        path = self.root / "sample.npz"
        # X 层分别加 0、10、20。Y 方向非线性，权重平均和最近层的结果可区分。
        self.volume = (np.array([0, 10, 20])[:, None, None] + np.array([0, 4, 16])[None, :, None]
                       + np.array([1, 2, 4, 8, 16])[None, None, :]).astype(np.float32)
        np.savez(path, data=self.volume, kx=[-1., 0., 1.], ky=[-1., 0., 1.], energy=ENERGY, E_unit=["eV"])
        loaded = self.command("builtin.data.load_source", path=str(path), auto_open=False)
        self.assertTrue(loaded.ok, loaded)
        self.source = loaded.source_id
        home = self.ws.create_page("builtin:home", source_id=self.source)
        self.assertTrue(home.ok, home)
        self.home = home.page_id

    def install(self, plugin_id, entry, items):
        project = self.root / plugin_id
        project.mkdir()
        declared = [
            {"point": point, "id": cid, "entry": cid.split(":")[1], "version": "1.0",
             "accepts": ">=1,<2", "applicable_dims": ["2d"] if point == EXT_DENOISE_METHODS else []}
            for point, cid in items
        ]
        manifest = {
            "manifest_version": 2, "id": plugin_id, "name": plugin_id, "version": "1.0.0",
            "api_version": "2.0", "requires_app": ">=2.3.0,<3.0.0", "entry_point": "entry:Plugin",
            "extensions": {"contributes": declared},
            "action_access": {"version": 1, "actions": {cid: "manual" for _, cid in items}},
        }
        (project / "plugin.json").write_text(json.dumps(manifest), encoding="utf-8")
        (project / "entry.py").write_text(entry, encoding="utf-8")
        built = build_package(project, self.root / "packages")
        receipt = self.admin.install_package(built.path, ui_confirmed=True)
        self.assertTrue(receipt["ok"], receipt)

    def command(self, name, **params):
        receipt = self.client.shell.execute_command(name, **params)
        self.assertTrue(receipt.ok, receipt)
        return receipt.result

    def snapshot(self, page_id):
        snap = self.client.data.capture_view_data(page_id=page_id, scope="page_raw")
        self.assertTrue(snap.is_read_only)
        self.assertEqual((snap.page_id, snap.source_id), (page_id, self.source))
        return snap

    def prepare(self, sampler_id, expected):
        page = self.ws.create_page("builtin:path_slice", source_id=self.source, parent_page_id=self.home,
                                   params={"path_nodes": [{"x": -1., "y": 0., "label": "L"},
                                                          {"x": 1., "y": 0., "label": "R"}],
                                           "sampler_id": sampler_id, "sampler_params": {"gain": 2.0},
                                           "thickness": .2})
        self.assertTrue(page.ok, page)
        pid = page.page_id
        self.assertEqual(self.ws.get_page(pid).parent_page_id, self.home)
        raw = self.snapshot(pid)
        self.assertEqual(raw.metadata["array_axis_order"], (1, 0))
        np.testing.assert_array_equal(raw.axes[0].values, [0., 1., 2.])
        np.testing.assert_array_equal(raw.axes[1].values, ENERGY)
        np.testing.assert_array_equal(raw.array, expected.T)
        node = {"id": "bg", "method": SUBTRACT, "enabled": True, "params": {"offset": 5.}}
        pending = self.client.pipeline.set_pipeline([node], page_id=pid)
        self.assertTrue(pending["ok"], pending)
        np.testing.assert_array_equal(self.snapshot(pid).array, expected.T)
        applied = self.client.pipeline.apply_async(page_id=pid)
        self.assertTrue(applied["ok"], applied)
        self.assertEqual(applied["status"], "applied")
        self.assertEqual(applied["execution_record"]["executed_steps"][0]["method_id"], SUBTRACT)
        processed = self.snapshot(pid)
        np.testing.assert_array_equal(processed.array, expected.T - 5)
        self.assertEqual(processed.metadata["page_denoise_applied_id"], pid)
        return pid

    def discover(self, page_id):
        result = self.command(SPECTRAL + "discover_external_analyses", page_id=page_id)
        self.assertTrue(result["ok"], result)
        return {item["analysis_id"]: item for item in result["analyses"]}

    def analyze(self, page_id, analysis_id, expected):
        item = self.discover(page_id)[analysis_id]
        self.assertTrue(item["available"], item)
        task = self.command(SPECTRAL + "run_external_analysis", analysis_id=analysis_id, page_id=page_id,
                            params={}, open_view=False, activate=False)
        self.assertTrue(task["ok"], task)
        deadline = time.monotonic() + 5
        while True:
            self.app.processEvents()
            result = self.command(SPECTRAL + "get_analysis_task", task_id=task["task_id"])
            if result["state"] in ("succeeded", "failed", "cancelled"):
                break
            self.assertLess(time.monotonic(), deadline, result)
            time.sleep(.005)
        self.assertEqual(result["state"], "succeeded", result)
        pid = result["page_id"]
        page = self.ws.get_page(pid)
        self.assertEqual(page.parent_page_id, page_id)
        record = page.provenance["params"]["external_analysis"]
        self.assertEqual(record["analysis_id"], analysis_id)
        self.assertEqual(record["provider_plugin_id"], analysis_id.split(":")[0])
        snap = self.snapshot(pid)
        np.testing.assert_array_equal(snap.array, expected)
        np.testing.assert_array_equal(snap.axes[0].values, ENERGY)
        self.assertEqual([axis.unit for axis in snap.axes], ["eV", "counts"])
        return pid

    def test_two_packages_and_missing_sampler(self):
        handle = self.ext.resolve(EXT_PATH_SAMPLERS, TRACK)
        surviving = self.ext.resolve(EXT_PATH_SAMPLERS, ALT)
        self.assertTrue(handle.is_valid() and surviving.is_valid())
        # 与回调独立的参考。Y 加权项为 6，X 平均为 10，倍率为 2，扣背景 5。
        weighted = np.array([[14, 16, 20, 28, 44], [34, 36, 40, 48, 64], [54, 56, 60, 68, 84]])
        path = self.prepare(TRACK, weighted)
        self.assertFalse(self.discover(path)[CHANGE]["available"])
        curve = self.analyze(path, MEAN, [29, 31, 35, 43, 59])
        self.analyze(curve, CHANGE, [0, 2, 6, 14, 30])

        disabled = self.admin.set_enabled("lab_track", False, ui_confirmed=True)
        self.assertTrue(disabled["ok"], disabled)
        self.assertFalse(handle.is_valid())
        self.assertTrue(surviving.is_valid())
        with self.assertRaises(ContributionNotFoundError) as error:
            self.ext.resolve(EXT_PATH_SAMPLERS, TRACK)
        self.assertIn(TRACK, str(error.exception))
        unavailable = self.discover(path)[MEAN]
        self.assertFalse(unavailable["available"])
        self.assertIn(TRACK, unavailable["unavailable_reason"])
        before = [p.page_id for p in self.ws.list_pages()]
        denied = self.command(SPECTRAL + "run_external_analysis", analysis_id=MEAN, page_id=path, params={})
        self.assertFalse(denied["ok"], denied)
        self.assertEqual([p.page_id for p in self.ws.list_pages()], before)
        self.assertNotIn(CHANGE, self.discover(curve))
        np.testing.assert_array_equal(self.snapshot(curve).array, [29, 31, 35, 43, 59])
        alternate = self.prepare(ALT, self.volume[:, 1, :])
        self.analyze(alternate, MEAN, [10, 11, 13, 17, 25])
        np.testing.assert_array_equal(self.snapshot(self.home).array, self.volume)
        enabled = self.admin.set_enabled("lab_track", True, ui_confirmed=True)
        self.assertTrue(enabled["ok"], enabled)
        self.assertFalse(handle.is_valid())
        self.assertTrue(self.ext.resolve(EXT_PATH_SAMPLERS, TRACK).is_valid())
        self.assertTrue(self.discover(path)[MEAN]["available"])
        np.testing.assert_array_equal(self.snapshot(path).array, weighted.T - 5)

        # 反向停用预处理和求均值的包。保留已交付的曲线，但不能默默跳过缺失的步骤重算。
        disabled = self.admin.set_enabled("lab_spectrum", False, ui_confirmed=True)
        self.assertTrue(disabled["ok"], disabled)
        self.assertFalse(surviving.is_valid())
        missing, = self.client.pipeline.missing_enabled_nodes(page_id=path)
        self.assertEqual(missing["method_id"], SUBTRACT)
        self.assertTrue(missing["reason"])
        blocked = self.client.pipeline.apply_async(page_id=path)
        self.assertFalse(blocked["ok"])
        self.assertEqual(blocked["code"], "missing_step_confirmation")
        self.assertTrue(blocked["requires_skip_confirmation"])
        self.assertNotIn(MEAN, self.discover(curve))
        self.analyze(curve, CHANGE, [0, 2, 6, 14, 30])
