# -*- coding: utf-8 -*-
"""``builtin.denoise``：清单、激活、共享源级去噪管线、Agent 工具与卡片回归。"""
from __future__ import annotations

import ast
import json
import logging
import os
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("MPLBACKEND", "Agg")

import numpy as np
from PyQt5.QtWidgets import QWidget

from bandscope.builtin.denoise.entry import (
    DENOISE_CARD_POSITIONS,
    DenoisePlugin,
    create_denoise_card,
    make_agent_tools,
)
from bandscope.builtin.denoise.pipeline import (
    PIPELINE_SERVICE_ID,
    SourceDenoisePipeline,
    _denoise_task,
    active_methods_from_nodes,
)
from bandscope.contracts.compute import TaskState
from bandscope.contracts.errors import StalePluginInstanceError
from bandscope.contracts.plugin import BandScopePlugin
from bandscope.contracts.services import (
    CORE_COMPUTE,
    CORE_DATA,
    EXT_AGENT_TOOLS,
    EXT_UI_SLOTS,
)
from bandscope.contracts.ui import DENOISE_CARD_ANCHOR
from bandscope.processing import denoise_config
from bandscope.processing.denoise_engines import DenoiseEngines
from tests.builtin.test_display_controls_support import (
    DENOISE_DIR,
    REPO_ROOT,
    ensure_app,
    make_harness_kernel,
    process_events,
    wait_until,
)
from tests.builtin.test_denoise_support import FakeComputeService, FakeDataService


def make_array(seed: int = 0) -> np.ndarray:
    rng = np.random.default_rng(seed)
    return rng.normal(size=(4, 4, 5)).astype(np.float32)


def active_payload(nodes):
    return active_methods_from_nodes(denoise_config.normalize_denoise_nodes(nodes))


class DenoiseManifestTests(unittest.TestCase):
    def test_plugin_json_is_protocol_v2(self):
        data = json.loads((DENOISE_DIR / "plugin.json").read_text(encoding="utf-8"))
        self.assertEqual(data["manifest_version"], 2)
        self.assertEqual(data["id"], "builtin.denoise")
        self.assertEqual(data["api_version"], "2.0")
        self.assertEqual(data["requires_app"], ">=2.0.0,<3.0.0")
        self.assertEqual(data["entry_point"], "entry:DenoisePlugin")
        self.assertEqual(
            data["provides_services"],
            [{"service_id": "builtin.denoise.pipeline", "version": "2.0", "role": "extension"}],
        )
        contributes = data["contributes"]
        self.assertEqual(contributes["ui_slots"], ["anchor:card.denoise"])
        self.assertEqual(
            set(contributes["agent_tools"]),
            {
                "builtin.denoise.apply_pipeline",
                "builtin.denoise.list_methods",
                "builtin.denoise.pipeline_state",
                "builtin.denoise.update_node",
            },
        )

    def test_entry_symbol_exists(self):
        tree = ast.parse((DENOISE_DIR / "entry.py").read_text(encoding="utf-8"))
        defined = {
            node.name
            for node in tree.body
            if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
        }
        self.assertIn("DenoisePlugin", defined)
        self.assertIn("create_denoise_card", defined)
        self.assertIn("make_agent_tools", defined)

    def test_product_manifest_entry_matches_directory(self):
        product = json.loads(
            (REPO_ROOT / "bandscope" / "builtin" / "product_manifest.json").read_text(
                encoding="utf-8"
            )
        )
        entry = next(
            item for item in product["bundled_plugins"] if item["id"] == "builtin.denoise"
        )
        self.assertEqual(entry["directory"], "denoise")
        self.assertEqual(
            entry["provides_services"],
            [{"service_id": "builtin.denoise.pipeline", "version": "2.0", "role": "extension"}],
        )
        self.assertIn(entry["status"], ("in_progress", "implemented"))


class DenoiseActivationTests(unittest.TestCase):
    def test_activation_contributes_anchor_card_agent_tools_and_pipeline_service(self):
        kernel = make_harness_kernel()
        instance = kernel.activate(DenoisePlugin(), plugin_id="builtin.denoise", version="2.0.0")
        self.addCleanup(kernel.shutdown)
        self.assertEqual(DENOISE_CARD_ANCHOR, "anchor:card.denoise")
        self.assertEqual(DENOISE_CARD_POSITIONS, ("before", "after", "inside_footer"))

        slots = list(kernel.contributions(EXT_UI_SLOTS))
        self.assertEqual(len(slots), 1)
        item = slots[0]
        self.assertEqual(item.item_id, "anchor:card.denoise")
        self.assertEqual(item.slot_id, "sidebar.right.cards")
        self.assertIsNone(item.anchor)
        self.assertIsNone(item.when)
        self.assertTrue(callable(item.widget_factory))
        self.assertIsNone(getattr(item.widget_factory, "__self__", None))

        tools = {tool.tool_id: tool for tool in kernel.contributions(EXT_AGENT_TOOLS)}
        self.assertEqual(
            set(tools),
            {
                "builtin.denoise.apply_pipeline",
                "builtin.denoise.list_methods",
                "builtin.denoise.pipeline_state",
                "builtin.denoise.update_node",
            },
        )
        for tool in tools.values():
            self.assertTrue((tool.handler is None) != (tool.command_id is None))
            self.assertTrue(callable(tool.handler))
            self.assertIsNone(getattr(tool.handler, "__self__", None))
            self.assertTrue(tool.description_plain)
            self.assertTrue(tool.parameters_schema)

        pipeline = instance.context.get_service(PIPELINE_SERVICE_ID)
        self.assertTrue(pipeline.health_check())
        self.assertEqual(pipeline.status(), "idle")
        self.assertEqual(pipeline.current_nodes(), [])

    def test_export_restore_state_and_deactivation_release(self):
        kernel = make_harness_kernel()
        plugin = DenoisePlugin()
        instance = kernel.activate(plugin, plugin_id="builtin.denoise", version="2.0.0")
        proxy = instance.context.get_service(PIPELINE_SERVICE_ID)
        pyramid = plugin.pipeline
        nodes = [
            {"id": "g1", "label": "高斯平滑", "params": {"sigma_kx": 0.5}, "enabled": True}
        ]
        proxy.set_pipeline(nodes)
        exported = plugin.export_state()
        self.assertEqual(exported["schema_version"], 2)
        self.assertEqual(exported["nodes"][0]["id"], "g1")
        self.assertEqual(exported["nodes"][0]["params"]["sigma_kx"], 0.5)
        self.assertIn("pages", exported)

        instance.deactivate()
        self.assertEqual(list(kernel.contributions(EXT_UI_SLOTS)), [])
        self.assertEqual(list(kernel.contributions(EXT_AGENT_TOOLS)), [])
        self.assertIsNone(kernel.service(PIPELINE_SERVICE_ID))
        self.assertFalse(pyramid.health_check())
        with self.assertRaises(StalePluginInstanceError):
            proxy.health_check()
        with self.assertRaises(StalePluginInstanceError):
            pyramid.set_pipeline(nodes)
        with self.assertRaises(StalePluginInstanceError):
            instance.context.get_service(PIPELINE_SERVICE_ID)
        kernel.shutdown()

    def test_restore_state_rebuilds_nodes_on_new_instance(self):
        kernel = make_harness_kernel()
        nodes = [
            {"id": "m1", "label": "中值滤波", "params": {"size_kx": 3, "size_ky": 3, "size_e": 3}}
        ]
        first = DenoisePlugin()
        first_instance = kernel.activate(first, plugin_id="builtin.denoise", version="2.0.0")
        state = {"schema_version": 1, "nodes": nodes}
        first.restore_state(state)
        self.assertEqual(first.pipeline.status(), "idle")
        self.assertEqual(first.pipeline.signature(), repr(active_payload(nodes)))
        first_instance.deactivate()

        second = DenoisePlugin()
        second_instance = kernel.activate(second, plugin_id="builtin.denoise", version="2.0.0")
        self.addCleanup(kernel.shutdown)
        second.restore_state(state)
        self.assertEqual(second.pipeline.current_nodes()[0]["id"], "m1")
        # 非法状态不破坏既有配置。
        second.restore_state({"schema_version": 99, "nodes": "bad"})
        self.assertEqual(second.pipeline.current_nodes()[0]["id"], "m1")
        second.restore_state({"schema_version": 1, "nodes": [{"label": "未知方法"}]})
        self.assertEqual(second.pipeline.current_nodes()[0]["id"], "m1")
        second_instance.deactivate()


class PipelineModelTests(unittest.TestCase):
    def setUp(self):
        self.array = make_array()
        self.data = FakeDataService(self.array, source_id="src-1", generation=7)
        self.compute = FakeComputeService("sync")
        self.pipeline = SourceDenoisePipeline(
            None, data_service=self.data, compute_service=self.compute
        )

    def tearDown(self):
        self.pipeline.close()

    def test_set_pipeline_normalizes_nodes_and_excludes_disabled(self):
        result = self.pipeline.set_pipeline(
            [
                {"id": "g1", "label": "高斯平滑", "params": {"sigma_kx": 0.5}, "enabled": True},
                {"id": "m1", "label": "中值滤波", "params": {}, "enabled": False},
                {"label": "None"},
            ]
        )
        self.assertTrue(result["ok"])
        self.assertEqual(result["status"], "pending")
        nodes = self.pipeline.current_nodes()
        self.assertEqual([node["id"] for node in nodes], ["g1", "m1"])
        self.assertEqual(nodes[0]["label"], "高斯平滑")
        self.assertEqual(
            nodes[0]["params"], {"sigma_kx": 0.5, "sigma_ky": 1.0, "sigma_e": 1.0}
        )
        self.assertFalse(nodes[1]["enabled"])
        active = self.pipeline.active_methods()
        self.assertEqual(len(active), 1)
        self.assertEqual(active[0]["id"], "g1")
        self.assertEqual(
            self.pipeline.signature(),
            repr(active_payload(nodes)),
        )
        with self.assertRaises(ValueError):
            self.pipeline.set_pipeline([{"label": "不存在的方法"}])
        # 失败后保留上一次有效配置。
        self.assertEqual(self.pipeline.current_nodes()[0]["id"], "g1")

    def test_sync_apply_matches_engine_and_records_submit_contract(self):
        events = []
        self.pipeline.add_listener(lambda payload: events.append(dict(payload)))
        nodes = [
            {"id": "g1", "label": "高斯平滑", "params": {"sigma_kx": 0.5}, "enabled": True}
        ]
        self.pipeline.set_pipeline(nodes)
        receipt = self.pipeline.apply_async()
        self.assertTrue(receipt["ok"], receipt)
        self.assertEqual(receipt["status"], "applied")
        self.assertEqual(self.pipeline.status(), "applied")
        self.assertEqual(len(self.compute.calls), 1)
        call = self.compute.calls[0]
        self.assertIs(call["fn"], _denoise_task)
        self.assertEqual(call["title"], "去噪流水线")
        self.assertEqual(call["owner_plugin_id"], "builtin.denoise")
        self.assertEqual(call["data_generation"], 7)
        self.assertEqual(call["timeout"], 120.0)
        self.assertTrue(call["heavy"])
        np.testing.assert_array_equal(call["inputs"]["data"], self.array)
        self.assertEqual(call["inputs"]["methods"], self.pipeline.active_methods())
        self.assertEqual(call["params"], {"signature": self.pipeline.signature()})
        self.assertEqual(self.data.calls[-1]["scope"], "source_raw")

        result = self.pipeline.result_array()
        self.assertIsNotNone(result)
        self.assertEqual(result.shape, self.array.shape)
        self.assertEqual(result.dtype, np.float32)
        self.assertFalse(result.flags.writeable)
        self.assertTrue(result.flags.c_contiguous)
        expected = DenoiseEngines.apply_pipeline(
            self.array,
            [{"label": "高斯平滑", "params": {"sigma_kx": 0.5, "sigma_ky": 1.0, "sigma_e": 1.0}}],
        )
        np.testing.assert_array_equal(result, expected)
        self.assertEqual(self.pipeline.committed_signature(), self.pipeline.signature())
        self.assertIs(self.pipeline.cached_result(), result)

        names = [event["event"] for event in events]
        self.assertIn("pipeline_edited", names)
        self.assertIn("state_changed", names)
        self.assertIn("pipeline_applied", names)
        self.assertEqual(events[-1]["state"], "applied")
        self.assertEqual(events[-1]["result_shape"], self.array.shape)
        self.assertEqual(events[-1]["cache_size"], 1)

    def test_cache_reuse_and_generation_or_signature_change_recompute(self):
        nodes_a = [
            {"id": "g1", "label": "高斯平滑", "params": {"sigma_kx": 1.0}, "enabled": True}
        ]
        nodes_b = [
            {"id": "m1", "label": "中值滤波", "params": {}, "enabled": True}
        ]
        self.pipeline.set_pipeline(nodes_a)
        first = self.pipeline.apply_async()
        self.assertTrue(first["ok"])
        result_a = self.pipeline.result_array()
        self.assertEqual(len(self.compute.calls), 1)

        second = self.pipeline.apply_async()
        self.assertTrue(second["ok"])
        self.assertTrue(second.get("cached"))
        self.assertEqual(len(self.compute.calls), 1)
        self.assertIs(self.pipeline.result_array(), result_a)
        self.assertEqual(self.pipeline.info()["cache_size"], 1)

        self.data.generation = 8
        third = self.pipeline.apply_async()
        self.assertTrue(third["ok"])
        self.assertEqual(len(self.compute.calls), 2)
        result_gen8 = self.pipeline.result_array()
        self.assertIsNot(result_gen8, result_a)
        np.testing.assert_array_equal(result_gen8, result_a)
        self.assertEqual(self.pipeline.info()["cache_size"], 2)

        self.pipeline.set_pipeline(nodes_b)
        self.pipeline.apply_async()
        self.assertEqual(len(self.compute.calls), 3)
        result_b = self.pipeline.result_array()
        np.testing.assert_array_equal(
            result_b,
            DenoiseEngines.apply_pipeline(
                self.array,
                [{"label": "中值滤波", "params": {"size_kx": 3, "size_ky": 3, "size_e": 3}}],
            ),
        )
        # 同代次切回旧签名命中缓存，不再提交计算。
        self.pipeline.set_pipeline(nodes_a)
        back = self.pipeline.apply_async()
        self.assertTrue(back.get("cached"))
        self.assertEqual(len(self.compute.calls), 3)
        self.assertIs(self.pipeline.result_array(), result_gen8)

    def test_apply_requests_untransformed_source_raw(self):
        """计算输入必须取未变换原始体：否则「改参数后再次提交」会二次去噪（§8 第 33 条）。"""
        self.pipeline.set_pipeline(
            [{"id": "g1", "label": "高斯平滑", "params": {"sigma_kx": 0.5}, "enabled": True}]
        )
        receipt = self.pipeline.apply_async()
        self.assertTrue(receipt["ok"], receipt)
        self.assertTrue(self.data.calls)
        for call in self.data.calls:
            self.assertEqual(call["scope"], "source_raw")
            self.assertFalse(call["include_source_transforms"])

    def test_empty_pipeline_restores_original_without_submit(self):
        self.pipeline.set_pipeline(
            [{"id": "g1", "label": "高斯平滑", "params": {}, "enabled": True}]
        )
        self.pipeline.apply_async()
        self.assertEqual(len(self.compute.calls), 1)
        self.assertIsNotNone(self.pipeline.result_array())
        self.pipeline.set_pipeline([])
        receipt = self.pipeline.apply_async()
        self.assertTrue(receipt["ok"])
        self.assertEqual(receipt["status"], "applied")
        self.assertIsNone(self.pipeline.result_array())
        self.assertEqual(self.pipeline.info()["cache_size"], 0)
        self.assertEqual(len(self.compute.calls), 1)
        self.assertEqual(self.pipeline.active_methods(), [])
        self.assertEqual(self.pipeline.signature(), repr([]))

    def test_invalid_parameters_and_missing_services_report_error_without_submit(self):
        self.pipeline.set_pipeline(
            [
                {
                    "id": "m1",
                    "label": "中值滤波",
                    "params": {"size_kx": 2, "size_ky": 3, "size_e": 3},
                    "enabled": True,
                }
            ]
        )
        receipt = self.pipeline.apply_async()
        self.assertFalse(receipt["ok"])
        self.assertEqual(receipt["code"], "invalid_params")
        self.assertEqual(self.pipeline.status(), "error")
        self.assertIn("中值滤波", self.pipeline.info()["message"])
        self.assertEqual(len(self.compute.calls), 0)
        self.assertEqual(len(self.data.calls), 1)

        empty = SourceDenoisePipeline(None)
        self.addCleanup(empty.close)
        empty.set_pipeline(
            [{"id": "g1", "label": "高斯平滑", "params": {}, "enabled": True}]
        )
        receipt = empty.apply_async()
        self.assertFalse(receipt["ok"])
        self.assertEqual(receipt["code"], "input_unavailable")
        self.assertEqual(empty.status(), "error")
        self.assertIsNone(empty.result_array())

    def test_failure_reports_error_and_keeps_config(self):
        compute = FakeComputeService("manual")
        pipeline = SourceDenoisePipeline(
            None, data_service=self.data, compute_service=compute
        )
        self.addCleanup(pipeline.close)
        pipeline.set_pipeline(
            [{"id": "g1", "label": "高斯平滑", "params": {}, "enabled": True}]
        )
        receipt = pipeline.apply_async()
        self.assertTrue(receipt["ok"])
        self.assertEqual(pipeline.status(), "running")
        self.assertEqual(receipt["task_id"], "fake-task-1")
        compute.complete(0, fail=RuntimeError("gaussian exploded"))
        self.assertEqual(pipeline.status(), "error")
        self.assertIn("gaussian exploded", pipeline.info()["message"])
        self.assertEqual(pipeline.current_nodes()[0]["id"], "g1")
        self.assertEqual(len(pipeline.active_methods()), 1)
        self.assertIsNone(pipeline.result_array())

        # 超时同样转为 error。
        pipeline.set_pipeline(
            [{"id": "g2", "label": "高斯平滑", "params": {}, "enabled": True}]
        )
        pipeline.apply_async()
        compute.complete_with_timeout(1)
        self.assertEqual(pipeline.status(), "error")
        self.assertIn("fake timeout", pipeline.info()["message"])

    def test_stale_async_results_never_overwrite_newer_state(self):
        compute = FakeComputeService("manual")
        pipeline = SourceDenoisePipeline(
            None, data_service=self.data, compute_service=compute
        )
        self.addCleanup(pipeline.close)
        events = []
        pipeline.add_listener(lambda payload: events.append(payload))
        nodes_a = [
            {"id": "g1", "label": "高斯平滑", "params": {"sigma_kx": 1.0}, "enabled": True}
        ]
        nodes_b = [
            {"id": "m1", "label": "中值滤波", "params": {}, "enabled": True}
        ]
        pipeline.set_pipeline(nodes_a)
        pipeline.apply_async()
        pipeline.set_pipeline(nodes_b)
        receipt = pipeline.apply_async()
        self.assertEqual(receipt["status"], "running")
        self.assertEqual(compute.calls[0]["task"].cancel_calls, 1)
        expected_b = DenoiseEngines.apply_pipeline(
            self.array,
            [{"label": "中值滤波", "params": {"size_kx": 3, "size_ky": 3, "size_e": 3}}],
        )
        # 新任务先完成。
        compute.complete(1)
        self.assertEqual(pipeline.status(), "applied")
        np.testing.assert_array_equal(pipeline.result_array(), expected_b)
        applied_count = sum(1 for event in events if event["event"] == "pipeline_applied")
        self.assertEqual(applied_count, 1)
        # 旧任务晚到：结果被丢弃，不覆盖新结果/状态。
        compute.complete(0)
        self.assertEqual(pipeline.status(), "applied")
        self.assertEqual(pipeline.info()["stale_discarded"], 1)
        np.testing.assert_array_equal(pipeline.result_array(), expected_b)
        self.assertEqual(
            sum(1 for event in events if event["event"] == "pipeline_applied"), 1
        )

        # 两次请求乱序：先完成的更旧请求在最新请求落地后到达被丢弃。
        nodes_c = [{"id": "c1", "label": "中值滤波", "params": {"size_kx": 3}, "enabled": True}]
        nodes_d = [{"id": "d1", "label": "中值滤波", "params": {"size_kx": 5}, "enabled": True}]
        pipeline.set_pipeline(nodes_c)
        pipeline.apply_async()  # index 2
        pipeline.set_pipeline(nodes_d)
        pipeline.apply_async()  # index 3
        compute.complete(3)
        expected_d = DenoiseEngines.apply_pipeline(
            self.array,
            [{"label": "中值滤波", "params": {"size_kx": 5, "size_ky": 3, "size_e": 3}}],
        )
        np.testing.assert_array_equal(pipeline.result_array(), expected_d)
        compute.complete(2)
        np.testing.assert_array_equal(pipeline.result_array(), expected_d)
        self.assertEqual(pipeline.status(), "applied")
        self.assertGreaterEqual(pipeline.info()["stale_discarded"], 2)

    def test_pending_edit_keeps_committed_lookup_for_transform(self):
        nodes_a = [
            {"id": "g1", "label": "高斯平滑", "params": {"sigma_kx": 0.5}, "enabled": True}
        ]
        nodes_b = [
            {"id": "g1", "label": "高斯平滑", "params": {"sigma_kx": 1.5}, "enabled": True}
        ]
        self.pipeline.set_pipeline(nodes_a)
        self.pipeline.apply_async()
        committed = self.pipeline.result_array()
        committed_signature = self.pipeline.signature()
        self.assertIsNotNone(committed)
        self.pipeline.set_pipeline(nodes_b)
        self.assertEqual(self.pipeline.status(), "pending")
        self.assertNotEqual(self.pipeline.signature(), committed_signature)
        self.assertEqual(self.pipeline.committed_signature(), committed_signature)
        self.assertIs(self.pipeline.result_array(), committed)
        self.assertIs(self.pipeline.committed_for("src-1", 7), committed)
        self.assertIsNone(self.pipeline.committed_for("src-1", 8))
        self.assertIsNone(self.pipeline.committed_for("src-other", 7))

    def test_close_cancels_active_task_and_clears_cache(self):
        compute = FakeComputeService("manual")
        pipeline = SourceDenoisePipeline(
            None, data_service=self.data, compute_service=compute
        )
        events = []
        pipeline.add_listener(lambda payload: events.append(payload))
        pipeline.set_pipeline(
            [{"id": "g1", "label": "高斯平滑", "params": {}, "enabled": True}]
        )
        pipeline.apply_async()
        self.assertEqual(pipeline.status(), "running")
        before = len(events)
        pipeline.close()
        self.assertEqual(compute.calls[0]["task"].cancel_calls, 1)
        self.assertFalse(pipeline.health_check())
        self.assertEqual(pipeline.result_array(), None)
        self.assertEqual(pipeline.info()["state"], "closed")
        self.assertEqual(len(events), before)  # close 后不再广播
        with self.assertRaises(StalePluginInstanceError):
            pipeline.set_pipeline([])
        with self.assertRaises(StalePluginInstanceError):
            pipeline.apply_async()
        with self.assertRaises(StalePluginInstanceError):
            pipeline.add_listener(lambda payload: None)
        # 晚到回调被静默丢弃。
        compute.complete(0)
        self.assertEqual(pipeline.status(), "closed")


class AgentToolTests(unittest.TestCase):
    def setUp(self):
        self.array = make_array()
        self.data = FakeDataService(self.array)
        self.compute = FakeComputeService("sync")
        self.pipeline = SourceDenoisePipeline(
            None, data_service=self.data, compute_service=self.compute
        )
        self.tools = {tool.tool_id: tool for tool in make_agent_tools(self.pipeline)}

    def tearDown(self):
        self.pipeline.close()

    def test_apply_and_state_handlers(self):
        apply_tool = self.tools["builtin.denoise.apply_pipeline"]
        state_tool = self.tools["builtin.denoise.pipeline_state"]
        receipt = apply_tool.handler(
            {"nodes": [{"id": "g1", "label": "高斯平滑", "params": {}}], "apply": True}
        )
        self.assertTrue(receipt["ok"], receipt)
        self.assertEqual(receipt["status"], "applied")
        self.assertEqual(self.pipeline.status(), "applied")
        self.assertIsNotNone(self.pipeline.result_array())
        self.assertEqual(len(self.compute.calls), 1)

        wrote_only = apply_tool.handler(
            {"nodes": [{"id": "g2", "label": "中值滤波", "params": {}}], "apply": False}
        )
        self.assertTrue(wrote_only["ok"])
        self.assertEqual(self.pipeline.status(), "pending")
        self.assertEqual(len(self.compute.calls), 1)

        state = state_tool.handler({})
        self.assertTrue(state["ok"])
        self.assertEqual(state["state"], "pending")
        self.assertEqual(state["signature"], self.pipeline.signature())

        bad = apply_tool.handler({"nodes": [{"label": "未知方法"}]})
        self.assertFalse(bad["ok"])
        self.assertEqual(bad["code"], "invalid_params")
        self.assertFalse(apply_tool.handler(["not", "a", "mapping"])["ok"])

        self.pipeline.close()
        stale = apply_tool.handler({"nodes": []})
        self.assertFalse(stale["ok"])
        self.assertEqual(stale["code"], "stale_instance")
        self.assertEqual(state_tool.handler({})["code"], "stale_instance")


class RealComputeIntegrationTests(unittest.TestCase):
    def test_local_compute_service_runs_pipeline_asynchronously(self):
        from bandscope.builtin.data.compute_service import LocalComputeService

        array = make_array(3)
        compute = LocalComputeService(
            backend_mode="CPU", logger=logging.getLogger("tests.denoise.compute")
        )
        pipeline = SourceDenoisePipeline(
            None,
            data_service=FakeDataService(array, generation=3),
            compute_service=compute,
        )
        try:
            pipeline.set_pipeline(
                [
                    {
                        "id": "m1",
                        "label": "中值滤波",
                        "params": {"size_kx": 3, "size_ky": 3, "size_e": 3},
                    }
                ]
            )
            receipt = pipeline.apply_async()
            self.assertTrue(receipt["ok"], receipt)
            self.assertIn(receipt["status"], ("running", "applied"))
            self.assertTrue(
                wait_until(lambda: pipeline.status() != "running", timeout=10.0),
                pipeline.info(),
            )
            self.assertEqual(pipeline.status(), "applied", pipeline.info())
            result = pipeline.result_array()
            self.assertFalse(result.flags.writeable)
            expected = DenoiseEngines.apply_pipeline(
                array,
                [{"label": "中值滤波", "params": {"size_kx": 3, "size_ky": 3, "size_e": 3}}],
            )
            np.testing.assert_array_equal(result, expected)
        finally:
            pipeline.close()
            compute.close()


class DenoiseCardWidgetTests(unittest.TestCase):
    class _ServicesPlugin(BandScopePlugin):
        def __init__(self, data_service, compute_service):
            self._data = data_service
            self._compute = compute_service

        def activate(self, ctx):
            ctx.register_service(CORE_DATA, self._data, version="2.0")
            ctx.register_service(CORE_COMPUTE, self._compute, version="2.0")

    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def setUp(self):
        self.kernel = make_harness_kernel()
        self.array = make_array(5)
        self.data = FakeDataService(self.array, generation=2)
        self.compute = FakeComputeService("sync")
        self.kernel.activate(
            self._ServicesPlugin(self.data, self.compute),
            plugin_id="builtin.data",
            version="2.0.0",
        )
        self.plugin = DenoisePlugin()
        self.instance = self.kernel.activate(
            self.plugin, plugin_id="builtin.denoise", version="2.0.0"
        )
        self.ctx = self.instance.context
        self.pipeline = self.ctx.get_service(PIPELINE_SERVICE_ID)
        self.raw_pipeline = self.plugin.pipeline
        self.parent = QWidget()

    def tearDown(self):
        try:
            self.instance.deactivate()
            self.parent.close()
            self.parent.deleteLater()
            process_events(self.app)
            self.kernel.shutdown()
        finally:
            process_events(self.app)

    def test_card_connect_pipeline_edit_commit_and_state_display(self):
        card = create_denoise_card(self.parent, self.ctx)
        self.assertEqual(card.objectName(), "denoise_card")
        self.assertEqual(card.pipeline_widget.objectName(), "denoise_pipeline")
        self.assertEqual(card.pipeline_widget._execution_state, "idle")

        nodes = [
            {"id": "g1", "label": "高斯平滑", "params": {"sigma_kx": 0.5}, "enabled": True}
        ]
        card.pipeline_widget.restore_state({"nodes": nodes}, block_signals=False)
        # restore_state(block_signals=False) 触发 edited -> set_pipeline 与 committed -> apply_async。
        self.assertEqual(self.pipeline.status(), "applied")
        self.assertIsNotNone(self.pipeline.result_array())
        self.assertEqual(len(self.compute.calls), 1)
        process_events(self.app)
        self.assertEqual(card.pipeline_widget._execution_state, "applied")
        self.assertIn("已应用", card.pipeline_widget.status_label._full_text)

        # 仅编辑不提交：真改参数使签名确实变化，管线进入 pending，已提交结果不变。
        committed_signature = self.pipeline.signature()
        committed_result = self.pipeline.result_array()
        card.pipeline_widget._nodes[0]["params"]["sigma_kx"] = 1.5
        card.pipeline_widget.pipeline_edited.emit()
        self.assertEqual(self.pipeline.status(), "pending")
        self.assertNotEqual(self.pipeline.signature(), committed_signature)
        self.assertEqual(self.pipeline.committed_signature(), committed_signature)
        self.assertIs(self.pipeline.result_array(), committed_result)
        self.assertIs(self.pipeline.committed_for("source-1", 2), committed_result)
        self.assertEqual(len(self.compute.calls), 1)
        process_events(self.app)
        self.assertEqual(card.pipeline_widget._execution_state, "pending")

        # 再次 committed：新签名提交计算并刷新 widget 状态。
        card.pipeline_widget.pipeline_committed.emit()
        self.assertEqual(self.pipeline.status(), "applied")
        self.assertEqual(len(self.compute.calls), 2)
        self.assertEqual(self.pipeline.signature(), repr(self.pipeline.active_methods()))
        np.testing.assert_array_equal(
            self.pipeline.result_array(),
            DenoiseEngines.apply_pipeline(self.array, self.pipeline.active_methods()),
        )
        process_events(self.app)
        self.assertEqual(card.pipeline_widget._execution_state, "applied")

        # 未再改参数时重复提交：同签名缓存命中，不新增计算任务。
        card.pipeline_widget.pipeline_committed.emit()
        self.assertEqual(self.pipeline.status(), "applied")
        self.assertEqual(len(self.compute.calls), 2)
        process_events(self.app)
        self.assertEqual(card.pipeline_widget._execution_state, "applied")

        # 管线被外部置为错误时，卡片同步显示错误状态。
        self.pipeline.set_pipeline(
            [{"id": "m1", "label": "中值滤波", "params": {"size_kx": 2}, "enabled": True}]
        )
        receipt = self.pipeline.apply_async()
        self.assertFalse(receipt["ok"])
        process_events(self.app)
        self.assertEqual(card.pipeline_widget._execution_state, "error")
        self.assertFalse(card.pipeline_widget.error_panel.isHidden())

    def test_widget_receives_pipeline_state_from_bridge(self):
        card = create_denoise_card(self.parent, self.ctx)
        self.pipeline.set_pipeline(
            [{"id": "g1", "label": "高斯平滑", "params": {}, "enabled": True}]
        )
        process_events(self.app)
        self.assertEqual(card.pipeline_widget._execution_state, "pending")
        self.pipeline.apply_async()
        process_events(self.app)
        self.assertEqual(card.pipeline_widget._execution_state, "applied")

    def test_deactivation_disposes_card_widgets(self):
        card = create_denoise_card(self.parent, self.ctx)
        self.instance.deactivate()
        process_events(self.app)
        self.assertFalse(self.raw_pipeline.health_check())
        with self.assertRaises(StalePluginInstanceError):
            self.pipeline.health_check()
        self.assertTrue(card._disposed)
        self.assertIsNone(card._pipeline)


if __name__ == "__main__":
    unittest.main()
