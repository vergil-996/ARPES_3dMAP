# -*- coding: utf-8 -*-
"""API 6 numeric actions on a real window: pages, NPZ volumes, trial and binding.

All data is synthetic and written under a temporary directory. The synthetic plugin
is installed into an isolated extension root through the real install transaction.
"""
from __future__ import annotations

import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
from PyQt5.QtWidgets import QApplication

from bandscope.app.plugin_result_pages import normalize_curves, normalize_map
from bandscope.app.volume_source import authorized_volume
from bandscope.extensions.api import (
    AnalysisCancelled,
    CancelToken,
    action_parameters_digest,
    parse_action_id,
)
from bandscope.extensions.plugin_host import PluginSession
from bandscope.extensions.plugin_manager import PluginManager
from tests.support.plugin_v6 import (
    V6_PLUGIN_ID,
    V6_PLUGIN_VERSION,
    api_v6_accepted,
    install_v6,
    write_four_d_source,
    write_static_source,
)
from tests.support.view_recipe import control_window

CURVE_X = np.array([0.0, 1.0, 2.0, 3.0])
CURVE_Y = np.array([1.0, 3.0, 2.0, 4.0])
CURVES_X = np.array([0.0, 0.5, 1.0])
CURVES_Y = np.array([[1.0, 2.0, 3.0], [2.0, 4.0, 6.0]])
DELAYS = (-5.0, -2.0, 3.0)


class NumericTaskIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self._temp = tempfile.TemporaryDirectory()
        self.addCleanup(self._temp.cleanup)
        self.root = Path(self._temp.name)
        self.ext_root = self.root / "extensions"
        self.results_dir = self.root / "plugin-results"
        install_v6(self.ext_root)
        self.manager = PluginManager(root=self.ext_root)
        self.addCleanup(self.manager.shutdown)
        with api_v6_accepted():
            self.manager.startup()
        self.assertTrue(self.manager.record(V6_PLUGIN_ID).ready,
                        self.manager.record(V6_PLUGIN_ID).load_error)
        self.window = control_window()
        self.addCleanup(self.window.close)
        self.window.plugin_results_dir = self.results_dir
        self.session = PluginSession(self.window, manager=self.manager)
        self.addCleanup(self.session.shutdown)

        self.source_4d_path = self.root / "four_d.npz"
        self.data_4d = write_four_d_source(self.source_4d_path)
        self.source_4d = self._load(self.source_4d_path)
        self.source_4d_session = self.window.source_manager.get(self.source_4d)
        self._create_input_pages()
        self.source_4d_pages = tuple(self.source_4d_session.page_ids)

    def _load(self, path):
        self.assertTrue(self.window.load_data(str(path)))
        identity = getattr(self.window.core, "source_identity", None)
        if identity is not None and identity.future is not None:
            identity.future.result(timeout=30)
        return self.window.source_manager.active_id

    def _create_input_pages(self):
        home = self.window.left_workspace.home_page_id
        common = {
            "source_page_id": home,
            "source_title": "四维原始数据",
            "data_scope_id": self.window.FULL_SCOPE_ID,
        }
        curve = self.window.add_plugin_result_page(
            title="输入曲线",
            params={
                "curve_kind": "plugin_curve",
                "plugin_analysis": {"plugin_id": "fixture", "title": "输入曲线"},
                "base_curve": {
                    "curve_kind": "plugin_curve",
                    "title": "输入曲线",
                    "source_title": "四维原始数据",
                    "label": "输入曲线",
                    "xlabel": "Energy (eV)",
                    "x_data": CURVE_X.tolist(),
                    "y_data": CURVE_Y.tolist(),
                },
            },
            **common,
        )
        curves = self.window.add_plugin_curves_page(
            title="输入曲线组",
            params={
                "plugin_analysis": {"plugin_id": "fixture", "title": "输入曲线组"},
                "curves": {
                    "xlabel": "Energy (eV)",
                    "ylabel": "强度（counts）",
                    "series": [
                        {"label": "原曲线", "x_data": CURVES_X.tolist(), "y_data": CURVES_Y[0].tolist()},
                        {"label": "加倍", "x_data": CURVES_X.tolist(), "y_data": CURVES_Y[1].tolist()},
                    ],
                },
            },
            **common,
        )
        mapped = self.window.add_plugin_map_page(
            title="输入二维图",
            params={
                "plugin_analysis": {"plugin_id": "fixture", "title": "输入二维图"},
                "map": {
                    "x": [-1.0, 0.0, 1.0],
                    "y": [2.0, 1.0, 0.0, -1.0],
                    "data": [[1.0, 2.0, 3.0, 4.0],
                             [5.0, 6.0, 7.0, 8.0],
                             [9.0, 10.0, 11.0, 12.0]],
                    "xlabel": "动量 k (1/Å)",
                    "ylabel": "能量 E (eV)",
                    "value_label": "强度",
                    "value_unit": "counts",
                    "x_unit": "1/Å",
                    "y_unit": "eV",
                },
            },
            **common,
        )
        self.assertIsNotNone(curve)
        self.assertIsNotNone(curves)
        self.assertIsNotNone(mapped)
        self.curve_page_id = curve.page_id
        self.curves_page_id = curves.page_id
        self.map_page_id = mapped.page_id

    def page_ids(self):
        return tuple(self.window.left_workspace.page_specs)

    def source_ids(self):
        return set(self.window.source_manager.session_ids())

    # -- 一维 / 曲线组 / 二维结果页 ------------------------------------
    def test_curve_action_registers_a_real_page(self):
        action_id = f"plugin:{V6_PLUGIN_ID}:shift_curve"
        receipt = self.session.run_action(
            action_id, self.source_4d, self.curve_page_id,
            {"offset": 1.25, "scale": 2.0, "method": "subtract"},
            request_id="int-curve",
        )
        self.assertTrue(receipt["ok"], receipt)
        self.assertEqual(receipt["request_id"], "int-curve")
        self.assertEqual(receipt["binding"]["source_id"], self.source_4d)
        self.assertEqual(receipt["binding"]["page_id"], self.curve_page_id)
        self.assertEqual(receipt["binding"]["input_kind"], "curve")
        self.assertTrue(receipt["result"]["registered"])
        page_id = receipt["result"]["page_id"]
        self.assertIn(page_id, self.window.left_workspace.page_specs)
        spec = self.window.left_workspace.page_by_id(page_id)
        self.assertEqual(spec.page_kind, "plugin_curve")
        self.assertEqual(spec.source_page_id, self.curve_page_id)
        context = self.window._get_plugin_curve_context(spec)
        expected = CURVE_Y * 2.0 - 1.25
        np.testing.assert_array_equal(context["y_data"], expected)
        np.testing.assert_array_equal(context["x_data"], CURVE_X)
        analysis = spec.params["plugin_analysis"]
        self.assertEqual(analysis["plugin_id"], V6_PLUGIN_ID)
        self.assertEqual(analysis["plugin_version"], V6_PLUGIN_VERSION)
        self.assertEqual(analysis["action_id"], action_id)
        self.assertEqual(analysis["method"], "plugin_action")
        self.assertEqual(analysis["parameters_digest"], receipt["provenance"]["parameters_digest"])
        self.assertEqual(analysis["parameters_digest"], action_parameters_digest(
            {"offset": 1.25, "scale": 2.0, "method": "subtract"}
        ))
        self.assertEqual(analysis["binding"]["page_id"], self.curve_page_id)
        # 原页面与当前页未被打断。
        original = self.window.left_workspace.page_by_id(self.curve_page_id)
        self.assertEqual(original.params["base_curve"]["y_data"], CURVE_Y.tolist())
        json.dumps(receipt)

    def test_curve_group_and_map_actions_register_real_pages(self):
        curves_id = f"plugin:{V6_PLUGIN_ID}:curve_group_average"
        curves_receipt = self.session.run_action(
            curves_id, self.source_4d, self.curves_page_id, {"gain": 0.25}, request_id="int-curves"
        )
        self.assertTrue(curves_receipt["ok"], curves_receipt)
        curves_page = self.window.left_workspace.page_by_id(curves_receipt["result"]["page_id"])
        self.assertEqual(curves_page.page_kind, "plugin_curves")
        snapshot = normalize_curves(curves_page.params)
        self.assertIsNotNone(snapshot)
        self.assertEqual([item["label"] for item in snapshot["series"]], ["原曲线", "加倍", "mean"])
        np.testing.assert_array_equal(snapshot["x"], CURVES_X)
        np.testing.assert_array_equal(snapshot["series"][0]["y_data"], CURVES_Y[0])
        np.testing.assert_array_equal(snapshot["series"][1]["y_data"], CURVES_Y[1])
        np.testing.assert_allclose(snapshot["series"][2]["y_data"], CURVES_Y.mean(axis=0) * 0.25)
        context = self.window._get_plugin_curves_context(curves_page)
        self.assertEqual(context["view"], "1d_comparison")
        self.assertEqual(len(context["curves"]), 3)

        map_id = f"plugin:{V6_PLUGIN_ID}:map_gain"
        map_receipt = self.session.run_action(
            map_id, self.source_4d, self.map_page_id, {"gain": 2.5, "tag": "real"}
        )
        self.assertTrue(map_receipt["ok"], map_receipt)
        self.assertEqual(map_receipt["validation"]["shape"], [3, 4])
        self.assertEqual([axis["role"] for axis in map_receipt["validation"]["axes"]], ["x", "y"])
        map_page = self.window.left_workspace.page_by_id(map_receipt["result"]["page_id"])
        self.assertEqual(map_page.page_kind, "plugin_map")
        normalized = normalize_map(map_page.params)
        self.assertIsNotNone(normalized)
        expected = np.array(
            [[1.0, 2.0, 3.0, 4.0], [5.0, 6.0, 7.0, 8.0], [9.0, 10.0, 11.0, 12.0]]
        ) * 2.5
        np.testing.assert_array_equal(normalized["data"], expected)
        self.assertEqual(normalized["value_label"], "Gained")
        self.assertEqual(normalized["value_unit"], "counts")
        self.assertEqual(normalized["x_unit"], "1/Å")
        self.assertEqual(normalized["y_unit"], "eV")
        self.assertEqual(normalized["xlabel"], "动量 k (1/Å)")
        self.assertEqual(normalized["ylabel"], "能量 E (eV)")
        context = self.window._get_plugin_map_context(map_page)
        self.assertEqual(context["view"], "plugin_map")
        np.testing.assert_array_equal(np.asarray(context["data"]), expected)
        self.assertEqual(map_page.params["plugin_analysis"]["action_id"], map_id)

    def test_curve_action_reads_input_page_from_an_inactive_source(self):
        other_path = self.root / "inactive_other.npz"
        write_static_source(other_path, shape=(3, 4, 2), seed=77)
        other_id = self._load(other_path)
        self.assertNotEqual(other_id, self.source_4d)
        self.assertEqual(self.window.source_manager.active_id, other_id)
        receipt = self.session.run_action(
            f"plugin:{V6_PLUGIN_ID}:shift_curve", self.source_4d, self.curve_page_id,
            {"offset": 1.0, "scale": 2.0}, request_id="int-inactive-page")
        self.assertTrue(receipt["ok"], receipt)
        self.assertEqual(receipt["binding"]["source_id"], self.source_4d)
        self.assertEqual(receipt["binding"]["page_id"], self.curve_page_id)
        page_id = receipt["result"]["page_id"]
        self.assertEqual(self.window.source_manager.active_id, other_id)
        self.assertEqual(self.window.source_manager.owner_of(page_id), self.source_4d)

    # -- 三维结果：另存 NPZ、重开为独立数据源、逐点核对 ------------------
    def test_volume_3d_action_saves_reopens_and_matches_independent_computation(self):
        path = self.root / "three_d.npz"
        source_data = write_static_source(path, shape=(4, 5, 3), seed=21)
        source_id = self._load(path)
        source_session = self.window.source_manager.get(source_id)
        original_pages = tuple(source_session.page_ids)
        original_core = self.window.core
        original_raw = np.array(original_core.raw_data, copy=True)
        action_id = f"plugin:{V6_PLUGIN_ID}:volume_filter"
        receipt = self.session.run_action(
            action_id, source_id, "", {"scale": 2.0, "bias": 1.0}, request_id="int-vol3d"
        )
        self.assertTrue(receipt["ok"], receipt)
        self.assertEqual(receipt["validation"]["kind"], "volume3d")
        self.assertEqual(receipt["validation"]["shape"], [4, 5, 3])
        self.assertEqual([axis["role"] for axis in receipt["validation"]["axes"]], ["X", "Y", "E"])
        self.assertEqual([axis["unit"] for axis in receipt["validation"]["axes"]], ["Å⁻¹", "Å⁻¹", "eV"])
        binding = receipt["binding"]
        self.assertEqual(binding["source_id"], source_id)
        self.assertEqual(binding["input_kind"], "volume3d")
        self.assertEqual(binding["ranges"], {"X": [0, 3], "Y": [0, 4], "E": [0, 2]})
        self.assertIsNone(binding["frames"])
        self.assertIsNone(binding["reference_frames"])
        self.assertEqual(binding["plugin_id"], V6_PLUGIN_ID)
        self.assertEqual(binding["plugin_version"], V6_PLUGIN_VERSION)
        self.assertTrue(binding["instance_token"])
        provenance = receipt["provenance"]
        self.assertEqual(provenance["method"], "plugin_action")
        self.assertEqual(provenance["action_id"], action_id)
        self.assertEqual(provenance["source_id"], source_id)
        self.assertEqual(provenance["parameters_digest"], action_parameters_digest({"scale": 2.0, "bias": 1.0}))
        result = receipt["result"]
        self.assertTrue(result["registered"])
        self.assertTrue(result["path"])
        self.assertEqual(result["path"], str(self.results_dir / Path(result["path"]).name))
        output_path = Path(result["path"])
        self.assertTrue(output_path.is_file())
        self.assertEqual(result["owning_source_id"], source_id)
        self.assertNotEqual(result["source_id"], source_id)
        self.assertIn(result["source_id"], self.source_ids())
        self.assertTrue(result["reopened"]["values_equal"])
        self.assertTrue(result["reopened"]["slice_equal"])
        self.assertEqual(result["reopened"]["roles"], ["X", "Y", "E"])

        # 文件内登记来源、方法、动作和参数摘要。
        with np.load(output_path, allow_pickle=False) as archive:
            self.assertEqual(str(archive["plugin_id"][0]), V6_PLUGIN_ID)
            self.assertEqual(str(archive["plugin_version"][0]), V6_PLUGIN_VERSION)
            self.assertEqual(str(archive["quantity"][0]), "Filtered")
            self.assertEqual(str(archive["origin_source_id"][0]), source_id)
            stored = json.loads(str(archive["analysis_params"][0]))
            self.assertEqual(stored["action_id"], action_id)
            self.assertEqual(stored["method"], "plugin_action")
            self.assertEqual(stored["parameters"], {"scale": 2.0, "bias": 1.0})
            self.assertEqual(stored["parameters_digest"], provenance["parameters_digest"])
            self.assertEqual(str(archive["analysis_title"][0]), receipt["result"]["title"])
            self.assertEqual([str(item) for item in archive["axis_order"]], ["X", "Y", "E"])

        # 重开数据源逐点等于独立计算。
        reopened = authorized_volume(self.window, result["source_id"])
        expected = (source_data.astype(np.float64) * 2.0 + 1.0).astype(np.float32)
        self.assertEqual(reopened["data"].shape, expected.shape)
        np.testing.assert_array_equal(reopened["data"], expected)
        np.testing.assert_array_equal(reopened["axes"][0]["values"], np.linspace(-1.0, 1.0, 4))
        np.testing.assert_array_equal(reopened["axes"][1]["values"], np.linspace(2.0, -2.0, 5))
        np.testing.assert_array_equal(reopened["axes"][2]["values"], np.linspace(1.0, -1.0, 3))
        self.assertEqual([axis["unit"] for axis in reopened["axes"]], ["Å⁻¹", "Å⁻¹", "eV"])

        # 原数据源保持不变。
        self.assertEqual(tuple(source_session.page_ids), original_pages)
        original_now = authorized_volume(self.window, source_id)
        np.testing.assert_array_equal(original_now["data"], source_data)
        self.assertIs(original_core, self.window.source_manager.get(source_id).state.get("core", original_core))
        np.testing.assert_array_equal(original_core.raw_data, original_raw)

    def test_volume_3d_ranges_bind_and_save_only_the_selected_window(self):
        path = self.root / "three_d_ranges.npz"
        source_data = write_static_source(path, shape=(4, 5, 3), seed=22)
        source_id = self._load(path)
        action_id = f"plugin:{V6_PLUGIN_ID}:volume_filter"
        receipt = self.session.run_action(
            action_id, source_id, "", {"scale": 0.5, "bias": -2.0},
            ranges={"X": [1, 2], "E": [0, 1]}, request_id="int-ranges",
        )
        self.assertTrue(receipt["ok"], receipt)
        self.assertEqual(receipt["validation"]["shape"], [2, 5, 2])
        self.assertEqual(
            receipt["binding"]["ranges"],
            {"X": [1, 2], "Y": [0, 4], "E": [0, 1]},
        )
        reopened = authorized_volume(self.window, receipt["result"]["source_id"])
        expected = (source_data[1:3, :, 0:2].astype(np.float64) * 0.5 - 2.0).astype(np.float32)
        np.testing.assert_array_equal(reopened["data"], expected)
        np.testing.assert_array_equal(reopened["axes"][0]["values"], np.linspace(-1.0, 1.0, 4)[1:3])
        np.testing.assert_array_equal(reopened["axes"][1]["values"], np.linspace(2.0, -2.0, 5))
        np.testing.assert_array_equal(reopened["axes"][2]["values"], np.linspace(1.0, -1.0, 3)[0:2])

    # -- 四维参考帧与跨帧联合计算 --------------------------------------
    def test_volume_4d_reference_and_joint_computation_survive_save_and_reopen(self):
        action_id = f"plugin:{V6_PLUGIN_ID}:volume4d_reference"
        receipt = self.session.run_action(
            action_id, self.source_4d, "", {"factor": 1.5},
            frames=[0, 1, 2], reference_frames=[0], request_id="int-vol4d",
        )
        self.assertTrue(receipt["ok"], receipt)
        self.assertEqual(receipt["validation"]["kind"], "volume4d")
        self.assertEqual(receipt["validation"]["shape"], [4, 5, 3, 3])
        self.assertEqual(
            [axis["role"] for axis in receipt["validation"]["axes"]],
            ["X", "Y", "E", "T"],
        )
        binding = receipt["binding"]
        self.assertEqual(binding["input_kind"], "volume4d")
        self.assertEqual(binding["frames"], [0, 1, 2])
        self.assertEqual(binding["reference_frames"], [0])
        self.assertEqual(binding["ranges"]["T"], [0, 2])
        result = receipt["result"]
        self.assertTrue(result["registered"])
        self.assertTrue(result["reopened"]["values_equal"])
        self.assertEqual(result["reopened"]["roles"], ["X", "Y", "E", "T"])

        reopened = authorized_volume(self.window, result["source_id"])
        reference = self.data_4d[..., 0:1].astype(np.float64)
        expected = ((self.data_4d.astype(np.float64) - reference) * 1.5).astype(np.float32)
        np.testing.assert_array_equal(reopened["data"], expected)
        np.testing.assert_array_equal(reopened["axes"][3]["values"], np.asarray(DELAYS))
        self.assertEqual(reopened["axes"][3]["unit"], "fs")
        self.assertEqual(reopened["axes"][0]["unit"], "Å⁻¹")
        # 原四维来源与页面归属保持不变。
        np.testing.assert_array_equal(authorized_volume(self.window, self.source_4d)["data"], self.data_4d)
        self.assertEqual(tuple(self.source_4d_session.page_ids), self.source_4d_pages)

    def test_volume_4d_selected_frames_keep_sequence_order_and_reference(self):
        action_id = f"plugin:{V6_PLUGIN_ID}:volume4d_reference"
        receipt = self.session.run_action(
            action_id, self.source_4d, "", {"factor": 1.0},
            frames=[2, 1], reference_frames=[1], request_id="int-frames",
        )
        self.assertTrue(receipt["ok"], receipt)
        self.assertEqual(receipt["binding"]["frames"], [1, 2])
        self.assertEqual(receipt["binding"]["reference_frames"], [1])
        self.assertEqual(receipt["validation"]["shape"], [4, 5, 3, 2])
        reopened = authorized_volume(self.window, receipt["result"]["source_id"])
        selected = self.data_4d[..., [1, 2]].astype(np.float64)
        reference = self.data_4d[..., 1:2].astype(np.float64)
        expected = (selected - reference).astype(np.float32)
        np.testing.assert_array_equal(reopened["data"], expected)
        np.testing.assert_array_equal(reopened["axes"][3]["values"], np.asarray([DELAYS[1], DELAYS[2]]))

    def test_volume_wrong_kind_and_invalid_binding_are_rejected_without_file(self):
        action_id = f"plugin:{V6_PLUGIN_ID}:volume_filter"
        before_sources = self.source_ids()
        wrong = self.session.run_action(action_id, self.source_4d, "", {"scale": 1.0, "bias": 0.0})
        self.assertFalse(wrong["ok"])
        self.assertEqual(wrong["code"], "wrong_input_kind")
        bad_reference = self.session.run_action(
            f"plugin:{V6_PLUGIN_ID}:volume4d_reference", self.source_4d, "",
            {"factor": 1.0}, frames=[1, 2], reference_frames=[0],
        )
        self.assertFalse(bad_reference["ok"])
        self.assertEqual(bad_reference["code"], "invalid_binding")
        bad_frame = self.session.run_action(
            f"plugin:{V6_PLUGIN_ID}:volume4d_reference", self.source_4d, "",
            {"factor": 1.0}, frames=[9], reference_frames=[9],
        )
        self.assertFalse(bad_frame["ok"])
        self.assertEqual(bad_frame["code"], "invalid_binding")
        self.assertEqual(self.source_ids(), before_sources)
        self.assertFalse(self.results_dir.exists())

    # -- 试用：不建页、不写文件 ----------------------------------------
    def test_trial_creates_no_page_and_no_file(self):
        pages_before = self.page_ids()
        sources_before = self.source_ids()
        mapped_before = len(self.window.left_workspace.page_specs)
        map_trial = self.session.run_action(
            f"plugin:{V6_PLUGIN_ID}:map_gain", self.source_4d, self.map_page_id,
            {"gain": 4.0}, trial=True, request_id="trial-map",
        )
        self.assertTrue(map_trial["ok"], map_trial)
        self.assertTrue(map_trial["trial"])
        self.assertFalse(map_trial["result"]["registered"])
        self.assertEqual(map_trial["result"]["page_id"], "")
        self.assertEqual(self.page_ids(), pages_before)
        self.assertEqual(len(self.window.left_workspace.page_specs), mapped_before)
        self.assertEqual(self.source_ids(), sources_before)

        volume_trial = self.session.run_action(
            f"plugin:{V6_PLUGIN_ID}:volume4d_reference", self.source_4d, "",
            {"factor": 2.0}, frames=[0, 1, 2], reference_frames=[0],
            trial=True, request_id="trial-volume",
        )
        self.assertTrue(volume_trial["ok"], volume_trial)
        self.assertEqual(volume_trial["validation"]["kind"], "volume4d")
        self.assertTrue(volume_trial["validation"]["values_sha256"])
        self.assertTrue(volume_trial["trial"])
        self.assertFalse(volume_trial["result"]["registered"])
        self.assertEqual(volume_trial["result"]["source_id"], "")
        self.assertEqual(volume_trial["result"]["path"], "")
        self.assertEqual(self.source_ids(), sources_before)
        self.assertEqual(self.page_ids(), pages_before)
        self.assertFalse(self.results_dir.exists())
        expected = (
            (self.data_4d.astype(np.float64) - self.data_4d[..., 0:1].astype(np.float64)) * 2.0
        ).astype(np.float64)
        digest = __import__("hashlib").sha256(
            np.ascontiguousarray(expected.astype("<f8")).tobytes(order="C")
        ).hexdigest()
        self.assertEqual(volume_trial["validation"]["values_sha256"], digest)

    # -- 绑定、未知与失效 ----------------------------------------------
    def test_binding_records_page_snapshot_and_plugin_instance(self):
        action_id = f"plugin:{V6_PLUGIN_ID}:read_only_map"
        receipt = self.session.run_action(
            action_id, self.source_4d, self.map_page_id, {}, request_id="bind-1"
        )
        self.assertTrue(receipt["ok"], receipt)
        binding = receipt["binding"]
        self.assertEqual(binding["plugin_id"], V6_PLUGIN_ID)
        self.assertEqual(binding["plugin_version"], V6_PLUGIN_VERSION)
        token = self.session.instance_token(V6_PLUGIN_ID)
        self.assertEqual(binding["instance_token"], token)
        self.assertEqual(binding["action_id"], action_id)
        self.assertEqual(parse_action_id(binding["action_id"]), (V6_PLUGIN_ID, "read_only_map"))
        self.assertEqual(binding["snapshot_id"], receipt["provenance"]["snapshot_id"])
        self.assertEqual(receipt["provenance"]["task_id"], receipt["task_id"])
        self.assertEqual(receipt["provenance"]["instance_token"], token)
        self.assertFalse(receipt["result"]["registered"])

    def test_unknown_plugin_action_and_undeclared_capability_in_window(self):
        from tests.support.plugin_v6 import (
            LEGACY_V5_ID, install_legacy_v5, install_legacy_v3, install_legacy_v2,
            LEGACY_V2_ID, LEGACY_V3_ID,
        )
        install_legacy_v5(self.ext_root)
        install_legacy_v2(self.ext_root)
        install_legacy_v3(self.ext_root)
        # 新登记的插件在会话重启后加载；另起管理器验证旧 API 不变。
        manager = PluginManager(root=self.ext_root)
        self.addCleanup(manager.shutdown)
        with api_v6_accepted():
            manager.startup()
        session = PluginSession(self.window, manager=manager)
        self.addCleanup(session.shutdown)
        for action_id, expected in (
            ("plugin:no_such_plugin:do", "unknown_plugin"),
            (f"plugin:{V6_PLUGIN_ID}:no_such_action", "unknown_action"),
            (f"plugin:{LEGACY_V5_ID}:do", "undeclared_capability"),
            (f"plugin:{LEGACY_V2_ID}:do", "undeclared_capability"),
            (f"plugin:{LEGACY_V3_ID}:do", "undeclared_capability"),
        ):
            with self.subTest(action_id=action_id):
                result = session.describe_action(action_id)
                self.assertFalse(result["ok"])
                self.assertEqual(result["code"], expected)
        self.assertFalse(any(item["plugin_id"] == LEGACY_V5_ID for item in session.list_actions()))
        self.assertIn(
            (f"{LEGACY_V3_ID}:demo", "演示动作", 50.0),
            session.integration_actions(),
        )

    # -- 分块读取、惰性输入与资源估算 ----------------------------------
    def test_volume_3d_chunked_action_matches_whole_window_and_independent_computation(self):
        path = self.root / "three_d_chunked.npz"
        source_data = write_static_source(path, shape=(4, 5, 3), seed=23)
        source_id = self._load(path)
        whole = self.session.run_action(
            f"plugin:{V6_PLUGIN_ID}:volume_filter", source_id, "",
            {"scale": 1.25, "bias": -0.5}, request_id="whole-3d",
        )
        self.assertTrue(whole["ok"], whole)
        whole_data = authorized_volume(self.window, whole["result"]["source_id"])["data"]
        chunked = self.session.run_action(
            f"plugin:{V6_PLUGIN_ID}:volume_filter_chunked", source_id, "",
            {"scale": 1.25, "bias": -0.5, "block_size": 2}, request_id="chunked-3d",
        )
        self.assertTrue(chunked["ok"], chunked)
        self.assertEqual(chunked["validation"]["kind"], "volume3d")
        self.assertEqual(chunked["validation"]["shape"], [4, 5, 3])
        self.assertEqual(chunked["binding"]["ranges"], {"X": [0, 3], "Y": [0, 4], "E": [0, 2]})
        chunked_data = authorized_volume(self.window, chunked["result"]["source_id"])["data"]
        expected = (source_data.astype(np.float64) * 1.25 - 0.5).astype(np.float32)
        np.testing.assert_array_equal(chunked_data, expected)
        np.testing.assert_array_equal(chunked_data, whole_data)
        self.assertEqual(chunked["result"]["title"], "分块三维结果")
        with np.load(chunked["result"]["path"], allow_pickle=False) as archive:
            self.assertEqual(str(archive["quantity"][0]), "Chunked Filtered")
            stored = json.loads(str(archive["analysis_params"][0]))
            self.assertEqual(stored["parameters"], {"scale": 1.25, "bias": -0.5, "block_size": 2})

    def test_volume_4d_chunked_action_matches_whole_window_and_keeps_scan_sequence(self):
        whole = self.session.run_action(
            f"plugin:{V6_PLUGIN_ID}:volume4d_reference", self.source_4d, "",
            {"factor": 1.5}, frames=[0, 1, 2], reference_frames=[0],
            request_id="whole-4d",
        )
        self.assertTrue(whole["ok"], whole)
        whole_data = authorized_volume(self.window, whole["result"]["source_id"])["data"]
        chunked = self.session.run_action(
            f"plugin:{V6_PLUGIN_ID}:volume4d_reference_chunked", self.source_4d, "",
            {"factor": 1.5, "block_size": 2}, frames=[0, 1, 2], reference_frames=[0],
            request_id="chunked-4d",
        )
        self.assertTrue(chunked["ok"], chunked)
        self.assertEqual(chunked["validation"]["shape"], [4, 5, 3, 3])
        self.assertEqual(chunked["binding"]["frames"], [0, 1, 2])
        self.assertEqual(chunked["binding"]["reference_frames"], [0])
        reopened = authorized_volume(self.window, chunked["result"]["source_id"])
        reference = self.data_4d[..., 0:1].astype(np.float64)
        expected = ((self.data_4d.astype(np.float64) - reference) * 1.5).astype(np.float32)
        np.testing.assert_array_equal(reopened["data"], expected)
        np.testing.assert_array_equal(reopened["data"], whole_data)
        np.testing.assert_array_equal(reopened["axes"][3]["values"], np.asarray(DELAYS))
        self.assertEqual(reopened["axes"][3]["unit"], "fs")
        with np.load(chunked["result"]["path"], allow_pickle=False) as archive:
            self.assertEqual(str(archive["quantity"][0]), "Chunked Reference subtracted")
            stored = json.loads(str(archive["analysis_params"][0]))
            self.assertEqual(stored["parameters"], {"factor": 1.5, "block_size": 2})

    def test_lazy_volume_input_blocks_overlap_scan_rule_and_cancel(self):
        item = self.session.capture_numeric_input(
            V6_PLUGIN_ID,
            "volume4d",
            source_id=self.source_4d,
            frames=[0, 2],
            reference_frames=[0],
            output_kind="volume4d",
        )
        self.assertTrue(item.lazy)
        self.assertFalse(item.materialized)
        self.assertEqual(item.shape, (4, 5, 3, 2))
        self.assertEqual(item.nbytes, 4 * 5 * 3 * 2 * 4)
        expected = self.data_4d[..., [0, 2]]
        kx = np.linspace(-1.0, 1.0, 4)
        ky = np.linspace(2.0, -2.0, 5)
        blocks_x = list(item.blocks("X", 2))
        self.assertEqual([(block.start, block.stop) for block in blocks_x], [(0, 1), (2, 3)])
        self.assertFalse(item.materialized)
        for index, (block, (start, stop)) in enumerate(zip(blocks_x, [(0, 1), (2, 3)])):
            self.assertEqual(block.axis, "X")
            self.assertEqual(block.index, index)
            self.assertEqual(block.size, 2)
            self.assertFalse(block.data.flags.writeable)
            self.assertFalse(block.axis_values.flags.writeable)
            self.assertEqual(block.shape, (2, 5, 3, 2))
            np.testing.assert_array_equal(block.data, expected[start : stop + 1])
            np.testing.assert_array_equal(block.axis_values, kx[start : stop + 1])

        overlap_blocks = list(item.blocks("Y", 3, overlap=1))
        self.assertEqual([(block.start, block.stop) for block in overlap_blocks], [(0, 2), (2, 4)])
        np.testing.assert_array_equal(overlap_blocks[0].data, expected[:, 0:3])
        np.testing.assert_array_equal(overlap_blocks[1].data, expected[:, 2:5])
        np.testing.assert_array_equal(overlap_blocks[0].axis_values, ky[0:3])
        np.testing.assert_array_equal(overlap_blocks[1].axis_values, ky[2:5])
        np.testing.assert_array_equal(
            overlap_blocks[0].data[:, 2:3], overlap_blocks[1].data[:, 0:1]
        )

        t_blocks = list(item.blocks("T", 1))
        self.assertEqual(len(t_blocks), 1)
        self.assertEqual((t_blocks[0].start, t_blocks[0].stop), (0, 1))
        np.testing.assert_array_equal(t_blocks[0].data, expected)
        np.testing.assert_array_equal(t_blocks[0].axis_values, np.asarray([DELAYS[0], DELAYS[2]]))

        token = CancelToken()
        iterator = item.blocks("X", 1, cancel=token)
        first = next(iterator)
        self.assertEqual(first.shape, (1, 5, 3, 2))
        token.cancel()
        with self.assertRaises(AnalysisCancelled):
            next(iterator)
        with self.assertRaises(AnalysisCancelled):
            next(item.blocks("X", 2, cancel=token))

        from bandscope.extensions.api import PluginActionError
        for call in (
            lambda: item.blocks("Z", 2),
            lambda: item.blocks("X", 0),
            lambda: item.blocks("X", 2, overlap=2),
        ):
            with self.assertRaises(PluginActionError) as context:
                call()
            self.assertEqual(context.exception.code, "invalid_binding")

        self.assertFalse(item.materialized)
        whole = item.data
        self.assertTrue(item.materialized)
        self.assertFalse(whole.flags.writeable)
        self.assertEqual(whole.shape, (4, 5, 3, 2))
        np.testing.assert_array_equal(whole, expected)
        self.assertEqual(item.reference_positions, (0,))

        mapped = self.session.capture_numeric_input(
            V6_PLUGIN_ID, "map2d", source_id=self.source_4d, page_id=self.map_page_id
        )
        with self.assertRaises(PluginActionError) as context:
            mapped.blocks("x", 2)
        self.assertEqual(context.exception.code, "wrong_input_kind")

    def test_volume_resource_estimate_refuses_over_limit_before_capture(self):
        path = self.root / "three_d_estimate.npz"
        write_static_source(path, shape=(4, 5, 3), seed=24)
        source_id = self._load(path)
        sources_before = self.source_ids()
        pages_before = self.page_ids()
        action_id = f"plugin:{V6_PLUGIN_ID}:volume_filter"

        with patch("bandscope.app.agent_volume.MAX_VOLUME_INPUT", 10), patch(
            "bandscope.extensions.plugin_host._LazyVolumeReader",
            side_effect=AssertionError("captured before resource estimate"),
        ):
            receipt = self.session.run_action(action_id, source_id, "", {"scale": 1.0, "bias": 0.0})
            self.assertFalse(receipt["ok"])
            self.assertEqual(receipt["code"], "resource_limit")
            estimate = receipt["details"]["estimate"]
            self.assertEqual(estimate["samples"], 4 * 5 * 3)
            self.assertEqual(estimate["input_bytes"], 4 * 5 * 3 * 4)
            self.assertEqual(estimate["output_bytes"], 4 * 5 * 3 * 4)
            for key in ("temp_bytes", "reopen_bytes", "free_bytes"):
                self.assertIn(key, estimate)
            with self.assertRaises(Exception) as context:
                self.session.capture_numeric_input(V6_PLUGIN_ID, "volume3d", source_id=source_id)
            self.assertEqual(context.exception.code, "resource_limit")
            self.assertEqual(context.exception.details["estimate"]["input_bytes"], 240)
        self.assertEqual(self.source_ids(), sources_before)
        self.assertEqual(self.page_ids(), pages_before)
        self.assertFalse(self.results_dir.exists())

        cap_cases = [
            ("bandscope.extensions.plugin_host.MAX_NUMERIC_INPUT_BYTES", 100, "input"),
            ("bandscope.extensions.plugin_host.MAX_NUMERIC_OUTPUT_BYTES", 100, "output"),
        ]
        for target, limit, kind in cap_cases:
            with self.subTest(target=target), patch(target, limit), patch(
                "bandscope.extensions.plugin_host._LazyVolumeReader",
                side_effect=AssertionError("captured before hard cap check"),
            ):
                receipt = self.session.run_action(
                    action_id, source_id, "", {"scale": 1.0, "bias": 0.0}
                )
                self.assertFalse(receipt["ok"])
                self.assertEqual(receipt["code"], "resource_limit")
                self.assertEqual(receipt["details"]["kind"], kind)
                self.assertEqual(receipt["details"]["limit"], limit)
                self.assertEqual(
                    receipt["details"]["estimate"]["input_bytes"], 4 * 5 * 3 * 4
                )
        self.assertEqual(self.source_ids(), sources_before)
        self.assertEqual(self.page_ids(), pages_before)
        self.assertFalse(self.results_dir.exists())


if __name__ == "__main__":
    unittest.main()
