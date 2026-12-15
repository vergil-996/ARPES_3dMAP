# -*- coding: utf-8 -*-
"""Stage 5: Agent full flow for the API 7 tri-axis slice plugin (offline doubles).

Real Qt window + synthetic NPZ + temporary project/extension roots. The model is a
scripted transport driving TaskController; no network, real model, user registry or
installed plugin is touched.

Contract note: API 7 trial instances are blocked from side effects by the host
(`create_axis_slices` returns `trial=True, registered=0` and creates no pages; see
`tests.extensions.test_plugin_host_v7`). The Agent flow therefore verifies the
trial click produces no pages, while the three-page acceptance (including comparison
with `_build_canvas_axis_slice_spec`) runs on an installed (non-trial) instance of
the same plugin source.
"""
from __future__ import annotations

import copy
import json
import os
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
from PyQt5.QtWidgets import QApplication, QPushButton

from bandscope.app import agent_projects
from bandscope.app.agent_projects import ProjectHost
from bandscope.app.agent_session_host import AgentSessionHost
from bandscope.app.agent_task_controller import TaskController
from bandscope.app_metadata import APP_VERSION
from bandscope.extensions import compat, packaging
from bandscope.extensions.api import (
    PluginCompatibilityError,
    PluginManifest,
    PluginHostV7,
)
from bandscope.extensions.plugin_host import PluginSession
from bandscope.extensions.plugin_manager import PluginManager, forget_plugin_modules
from bandscope.extensions.projects import ProjectStore
from bandscope.ui.agent_cards import make_card
from tests.integration.test_agent_task_controller import (
    FakeClock,
    FakeConfig,
    ScriptedTransport,
    answer,
    tool_reply,
)
from tests.support.agent_projects import FakeProjectRunner, project_root_env
from tests.support.plugin_v6 import (
    LEGACY_V2_ID,
    LEGACY_V3_ID,
    LEGACY_V5_ID,
    install_legacy_v2,
    install_legacy_v3,
    install_legacy_v5,
)
from tests.support.plugin_v7 import (
    V7_FLOW_ENTRY_SOURCE,
    V7_FLOW_PLUGIN_ID,
    V7_FLOW_README,
    V7_FLOW_SELFTEST_JSON,
    V7_FLOW_SELFTEST_SOURCE,
    install_flow_v7,
    v7_flow_files,
    v7_flow_manifest,
)
from tests.support.plugins import (
    DEFAULT_ENTRY_SOURCE,
    install_synthetic,
    make_plugin_archive,
    manifest_payload,
)
from tests.support.view_recipe import control_window, synthetic_npz

API_SECTION_TERMS = (
    "create_axis_slices",
    "host_axis_slices",
    "api_version: 7",
    "当前活动数据源",
    "当前正在显示的三维页",
    "trial=True",
    "不建页",
    "registered=0",
    "未登记",
    "source_page_id",
    "source_title",
    "registered",
    "slices",
    "completed_planes",
    "failed_planes",
    "details",
)


def find_slice_button(card_widget):
    buttons = [
        button for button in card_widget.findChildren(QPushButton)
        if button.text() == "生成三向切片"
    ]
    if len(buttons) != 1:
        raise AssertionError(
            "expected one slice button, got " + repr([b.text() for b in buttons])
        )
    return buttons[0]


def axis_context(window, spec):
    raw, coords = window._get_display_state_for_spec(spec)
    if raw is None or coords is None:
        raise AssertionError("no display state for spec " + str(spec.page_id))
    return window._get_axis_integral_context(spec, raw, coords)


class QueryPluginApiTests(unittest.TestCase):
    """Requirement 1: the assistant can retrieve the API 7 section and example."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="bandscope-v7-query-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self._env = project_root_env(self.root / "plugin-projects")
        self._env.__enter__()
        self.addCleanup(self._env.__exit__, None, None, None)
        window = SimpleNamespace(plugin_session=None)
        self.host = ProjectHost(window)
        self.addCleanup(self.host.shutdown)

    def call(self, args):
        return self.host.handlers()["query_plugin_api"](args)

    def test_query_plugin_api_exposes_axis_slices_v7_contract(self):
        section = self.call({"section": "axis_slices_v7"})
        self.assertTrue(section["ok"], section)
        self.assertEqual(section["count"], 1)
        item = section["sections"][0]
        self.assertEqual(item["id"], "axis_slices_v7")
        body = item["body"]
        for term in API_SECTION_TERMS:
            self.assertIn(term, body, term)
        self.assertIn("试用", body)
        self.assertIn("stale_instance", body)
        self.assertIn("not_current_page", body)
        self.assertIn("not_3d_page", body)
        self.assertTrue(item["examples"])
        code = "\n".join(example["code"] for example in item["examples"])
        self.assertIn("create_axis_slices", code)
        self.assertIn("QPushButton", code)
        self.assertIn("PluginHostV7", code)

        searched = self.call({"query": "create_axis_slices"})
        self.assertTrue(searched["ok"], searched)
        self.assertGreaterEqual(searched["count"], 1)
        self.assertEqual(searched["sections"][0]["id"], "axis_slices_v7")
        self.assertIn("host_axis_slices", searched["sections"][0]["body"])

        manifest = self.call({"section": "manifest"})
        manifest_body = manifest["sections"][0]["body"]
        self.assertIn("host_axis_slices", manifest_body)
        self.assertIn("API 7", manifest_body)


class RealWindowCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="bandscope-v7-flow-")
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.projects_root = self.base / "plugin-projects"
        self.ext_root = self.base / "extensions"
        self.out = self.base / "out"
        self.out.mkdir(parents=True)
        self._env = project_root_env(self.projects_root)
        self._env.__enter__()
        self.addCleanup(self._env.__exit__, None, None, None)
        self._forget_ids = {V7_FLOW_PLUGIN_ID}
        self.addCleanup(self._forget_modules)

        self.data_path = self.base / "source.npz"
        synthetic_npz(self.data_path, seed=4, descending=True)
        self.window = control_window()
        self.addCleanup(self.window.close)
        self.assertTrue(self.window.load_data(str(self.data_path)))
        identity = getattr(self.window.core, "source_identity", None)
        if identity is not None and getattr(identity, "future", None) is not None:
            identity.future.result(timeout=30)
        self.source_id = self.window.source_manager.active_id
        self.workspace = self.window.left_workspace
        self.home_id = self.workspace.home_page_id
        self.assertTrue(self.home_id)
        old = getattr(self.window, "plugin_session", None)
        if old is not None:
            old.shutdown()
        self.window.plugin_session = None
        self.manager = None
        self.session = None

    def _forget_modules(self):
        for plugin_id in sorted(self._forget_ids):
            try:
                forget_plugin_modules(plugin_id)
            except Exception:
                pass

    def start_session(self, install=None):
        manager = PluginManager(root=self.ext_root)
        if install is not None:
            install(self.ext_root)
        manager.startup()
        session = PluginSession(self.window, manager=manager)
        session.mount_cards(self.window.page_render)
        self.window.plugin_session = session
        self.manager = manager
        self.session = session
        self.addCleanup(self._shutdown_session)
        return manager, session

    def _shutdown_session(self):
        if self.session is not None:
            try:
                self.session.shutdown()
            except Exception:
                pass
        if self.manager is not None:
            try:
                self.manager.shutdown()
            except Exception:
                pass

    def new_agent_host(self):
        self.config = FakeConfig(self.base / "agent-config")
        self.config.directory = str(self.out)
        self.events = []
        self.transports = {}
        self.project_host = ProjectHost(self.window)
        self.addCleanup(self.project_host.shutdown)

        def factory(session_id):
            key = str(session_id or "")
            transport = self.transports.get(key)
            if transport is None:
                transport = ScriptedTransport()
                self.transports[key] = transport
            return transport

        self.agent_host = AgentSessionHost(
            self.window,
            self.config,
            listener=self.events.append,
            transport_factory=factory,
            clock_factory=lambda sid: FakeClock(),
            project_host=self.project_host,
        )
        self.addCleanup(self._close_agent_host)
        return self.agent_host

    def _close_agent_host(self):
        try:
            self.agent_host.close()
        except Exception:
            pass

    def new_controller(self):
        if getattr(self, "agent_host", None) is None:
            self.new_agent_host()
        session_id = uuid.uuid4().hex
        controller = self.agent_host.controller_for(session_id)
        self.assertIsNotNone(controller)
        controller.set_policy("auto")
        controller.approve_image = lambda png, page: True
        transport = self.transports.setdefault(session_id, ScriptedTransport())
        return controller, session_id, transport

    def spin(self, predicate, timeout=20.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if getattr(self, "agent_host", None) is not None:
                self.agent_host.tick()
            self.app.processEvents()
            if predicate():
                return True
            time.sleep(0.004)
        if getattr(self, "agent_host", None) is not None:
            self.agent_host.tick()
        self.app.processEvents()
        return bool(predicate())

    @staticmethod
    def tool_entries(controller, name=None):
        entries = []
        session = getattr(controller, "session", None)
        for entry in list(getattr(session, "entries", []) or []):
            if not isinstance(entry, dict) or entry.get("kind") != "tool":
                continue
            if name is not None and entry.get("name") != name:
                continue
            entries.append(entry)
        return entries

    def card_events(self, session_id, kind=None):
        result = []
        for event in self.events:
            if event.get("type") != "card":
                continue
            if str(event.get("session_id") or "") != str(session_id):
                continue
            card = event.get("card")
            if not isinstance(card, dict):
                continue
            if kind is not None and card.get("kind") != kind:
                continue
            result.append(card)
        return result

    @staticmethod
    def open_permission_cards(events, session_id):
        cards = []
        for event in events:
            if event.get("type") != "card":
                continue
            if str(event.get("session_id") or "") != str(session_id):
                continue
            card = event.get("card")
            if isinstance(card, dict) and card.get("kind") == "permission" \
                    and card.get("status") == "open":
                cards.append(card)
        return cards

    @staticmethod
    def open_choice_cards(events, session_id):
        cards = []
        for event in events:
            if event.get("type") != "card":
                continue
            if str(event.get("session_id") or "") != str(session_id):
                continue
            card = event.get("card")
            if isinstance(card, dict) and card.get("kind") == "choice" \
                    and card.get("status") == "open":
                cards.append(card)
        return cards


class TriAxisAgentFlowTests(RealWindowCase):
    def test_agent_flow_make_check_test_trial_click_end_trial(self):
        self.start_session()
        controller, sid, transport = self.new_controller()
        self.assertEqual(controller.set_work_mode("authoring"), True)
        pid = V7_FLOW_PLUGIN_ID
        manifest = v7_flow_manifest(pid)

        def call(name, args_fn, cid):
            def reply(_body):
                args = args_fn() if callable(args_fn) else dict(args_fn)
                return tool_reply(name, args, cid=cid)
            return reply

        def write_args(path, content, request_id, baseline_fn):
            def build():
                if baseline_fn is None:
                    baseline = ""
                else:
                    baseline = baseline_fn()
                return {
                    "project_id": pid, "path": path, "content": content,
                    "baseline": baseline, "request_id": request_id,
                }
            return build

        store_view = {"store": None}

        def baseline(path):
            return lambda: store_view["store"].digest(pid, path)

        transport.push(
            call("query_plugin_api", {"section": "axis_slices_v7"}, "q1"),
            call("write_project_file", lambda: {
                "project_id": pid, "path": "plugin.json",
                "content": json.dumps(manifest, ensure_ascii=False),
                "baseline": "", "request_id": "create-1",
            }, "w0"),
            call("write_project_file",
                 write_args("entry.py", V7_FLOW_ENTRY_SOURCE, "w-entry",
                            baseline("entry.py")), "w1"),
            call("write_project_file",
                 write_args("README.md", V7_FLOW_README, "w-readme",
                            baseline("README.md")), "w2"),
            call("write_project_file",
                 write_args("tests/selftest.json", V7_FLOW_SELFTEST_JSON,
                            "w-selftest-json", None), "w3"),
            call("write_project_file",
                 write_args("tests/selftest.py", V7_FLOW_SELFTEST_SOURCE,
                            "w-selftest-py", None), "w4"),
            call("check_project", {"project_id": pid}, "check-1"),
            call("test_project", {"project_id": pid, "request_id": "test-1"}, "test-1"),
            call("load_project", {"project_id": pid, "request_id": "load-1"}, "load-1"),
            answer("已完成插件制作并热加载试用。"),
        )

        store_view["store"] = self.project_host.store
        runners = []

        def runner_factory():
            runner = FakeProjectRunner()
            runners.append(runner)
            return runner

        self.assertTrue(controller.send(
            "帮我在去噪下面加一个按钮，点一下从当前三维图生成三个方向的切片"
        ))
        with patch.object(
            agent_projects, "_isolation_state",
            return_value={"ok": True, "reason": "verified", "detail": ""},
        ), patch.object(
            agent_projects, "_default_test_runner", side_effect=runner_factory
        ):
            self.assertTrue(self.spin(
                lambda: controller.snapshot()["state"] == "done", timeout=30.0
            ), controller.snapshot())

        self.assertEqual(controller.snapshot()["state"], "done")
        self.assertEqual(controller.snapshot()["pending_cards"], [])
        self.assertEqual(len(self.tool_entries(controller, "load_project")), 1)
        self.assertEqual(len(runners), 1)
        self.assertTrue(runners[0].closed)

        query_receipt = self.tool_entries(controller, "query_plugin_api")[0]["result"]
        self.assertTrue(query_receipt["ok"], query_receipt)
        section = query_receipt["sections"][0]
        self.assertEqual(section["id"], "axis_slices_v7")
        for term in ("create_axis_slices", "host_axis_slices", "api_version: 7",
                     "registered=0", "source_page_id", "completed_planes", "details"):
            self.assertIn(term, section["body"], term)
        self.assertTrue(section["examples"])

        write_results = [entry["result"] for entry in
                         self.tool_entries(controller, "write_project_file")]
        self.assertEqual(len(write_results), 5)
        self.assertTrue(all(item.get("ok") for item in write_results), write_results)
        self.assertTrue(write_results[0].get("created"))

        check_receipt = self.tool_entries(controller, "check_project")[0]["result"]
        self.assertTrue(check_receipt["ok"], check_receipt)
        self.assertEqual(check_receipt.get("errors"), [])

        test_receipt = self.tool_entries(controller, "test_project")[0]["result"]
        self.assertTrue(test_receipt["ok"], test_receipt)
        self.assertEqual(test_receipt["status"], "passed")
        self.assertTrue(test_receipt["passed"])
        self.assertEqual(len(test_receipt["samples"]), 1)
        self.assertTrue(test_receipt["samples"][0]["ok"])

        load_receipt = self.tool_entries(controller, "load_project")[0]["result"]
        self.assertTrue(load_receipt["ok"], load_receipt)
        self.assertEqual(load_receipt["status"], "loaded")
        self.assertEqual(load_receipt["state"], "running")
        self.assertTrue(load_receipt["trial"]["active"])
        self.assertEqual(load_receipt["trial"]["state"], "running")

        plugin_cards = self.card_events(sid, kind="plugin")
        self.assertTrue(plugin_cards)
        latest = plugin_cards[-1]
        self.assertEqual(latest["project_id"], pid)
        self.assertEqual(latest["status"], "loaded")
        self.assertEqual(latest["test"]["state"], "passed")
        self.assertIn("end_trial", latest["actions"])
        card_widget = make_card(latest, lambda *args, **kwargs: None, active=True)
        self.addCleanup(card_widget.deleteLater)
        self.assertIn("已热加载", card_widget.status_label.text())
        self.assertIn("测试通过", card_widget.test_label.text())
        self.assertEqual(latest["id"], "plugin-" + pid)
        card_id = latest["id"]

        record = self.manager.record(pid)
        self.assertIsNotNone(record)
        self.assertTrue(record.ready, record.load_error)
        self.assertEqual(record.origin, "sandbox")
        self.assertTrue(self.session.plugin_in_trial(pid))
        mounted = self.window.page_render._extension_cards.get(pid)
        self.assertIsNotNone(mounted)
        button = find_slice_button(mounted[0])
        plugin = record.instance
        self.assertIs(plugin.button, button)

        self.workspace.activate_page(self.home_id)
        before_pages = set(self.workspace.page_specs)
        before_views = list(self.workspace.view_order)
        button.click()
        receipt = plugin.last_receipt
        self.assertIsInstance(receipt, dict)
        # API 7 contract: trial instances are detected by the host and create no pages.
        self.assertTrue(receipt["ok"], receipt)
        self.assertTrue(receipt["trial"], receipt)
        self.assertEqual(receipt["registered"], 0)
        self.assertEqual(receipt["status"], "succeeded")
        self.assertEqual(receipt["code"], "")
        self.assertEqual(
            [item["plane"] for item in receipt["slices"]], ["xy", "xz", "yz"]
        )
        self.assertEqual(receipt["completed_planes"], ["xy", "xz", "yz"])
        self.assertEqual(receipt["failed_planes"], [])
        self.assertTrue(all(not item["registered"] for item in receipt["slices"]))
        self.assertTrue(all(item["page_id"] == "" for item in receipt["slices"]))
        self.assertIn("试用", receipt["message"])
        self.assertIn("未登记", receipt["message"])
        self.assertEqual(set(self.workspace.page_specs), before_pages)
        self.assertEqual(self.workspace.view_order, before_views)
        self.assertEqual(self.workspace.current_spec().page_id, self.home_id)

        ended = controller.plugin_action(card_id, "end_trial")
        self.assertTrue(ended["ok"], ended)
        self.assertEqual(ended.get("trial_state"), "ended")
        self.assertIsNone(self.manager.record(pid))
        self.assertNotIn(pid, self.window.page_render._extension_cards)
        self.assertEqual(self.session.plugin_lifecycle(pid)[0], "not_running")
        after_cards = self.card_events(sid, kind="plugin")
        self.assertEqual(after_cards[-1]["status"], "not_loaded")
        self.assertNotIn("end_trial", after_cards[-1]["actions"])

        # Old button click after ending the trial returns a structured stale receipt.
        button.click()
        stale = plugin.last_receipt
        self.assertFalse(stale["ok"], stale)
        self.assertEqual(stale["status"], "rejected")
        self.assertEqual(stale["code"], "stale_instance")
        self.assertEqual(stale["message"], "插件实例已失效，请使用当前实例。")
        self.assertEqual(stale["registered"], 0)
        self.assertTrue(all(item.get("code") == "stale_instance"
                            for item in stale.get("slices") or []))
        self.assertEqual(stale.get("failed_planes"), [])
        self.assertEqual(set(self.workspace.page_specs), before_pages)
        self.assertEqual(self.workspace.view_order, before_views)

    def test_compat_and_capability_rejections(self):
        self.start_session()
        self.new_agent_host()
        pid_low = "tri_axis_low_api"
        low_manifest = v7_flow_manifest(pid_low, api_version=6,
                                        capabilities=["host_axis_slices"])
        verdict = compat.evaluate_compatibility(
            name="三向切片按钮", requires_app=APP_VERSION, api_version=6,
            capabilities=["host_axis_slices"], app_version=APP_VERSION,
        )
        self.assertFalse(verdict.ok)
        self.assertIn("host_axis_slices", verdict.reason)
        self.assertIn("接口版本 7", verdict.reason)
        self.assertIn("api_version", verdict.reason)
        parsed = PluginManifest.from_mapping(low_manifest)
        with self.assertRaises(PluginCompatibilityError) as caught:
            parsed.check_compatibility(APP_VERSION)
        self.assertIn("接口版本 7", str(caught.exception))

        receipt = self.project_host.handlers()["write_project_file"]({
            "project_id": pid_low, "path": "plugin.json",
            "content": json.dumps(low_manifest, ensure_ascii=False),
            "baseline": "", "request_id": "low-1",
        })
        self.assertFalse(receipt["ok"], receipt)
        self.assertEqual(receipt["error_code"], "invalid_manifest")
        self.assertIn("接口版本 7", receipt["message"])
        self.assertFalse((self.projects_root / pid_low).exists())

        missing_manifest = dict(low_manifest)
        missing_manifest.pop("capabilities")
        missing_receipt = self.project_host.handlers()["write_project_file"]({
            "project_id": pid_low, "path": "plugin.json",
            "content": json.dumps(missing_manifest, ensure_ascii=False),
            "baseline": "", "request_id": "low-2",
        })
        self.assertFalse(missing_receipt["ok"], missing_receipt)
        self.assertEqual(missing_receipt["error_code"], "invalid_manifest")
        self.assertIn("capabilities", missing_receipt["message"])

        pid_nocap = "tri_axis_nocap"
        self._forget_ids.add(pid_nocap)
        nocap_manifest = v7_flow_manifest(pid_nocap, capabilities=["opacity_multiplier"])
        self.project_host.store.create(
            pid_nocap, manifest=nocap_manifest, files=v7_flow_files()
        )
        checked = self.project_host.handlers()["check_project"]({"project_id": pid_nocap})
        self.assertTrue(checked["ok"], checked)
        loaded = self.project_host.handlers()["load_project"]({
            "project_id": pid_nocap, "request_id": "nocap-load",
        })
        self.assertTrue(loaded["ok"], loaded)
        self.assertEqual(loaded["status"], "loaded")
        record = self.manager.record(pid_nocap)
        self.assertTrue(record.ready, record.load_error)
        self.workspace.activate_page(self.home_id)
        before_pages = set(self.workspace.page_specs)
        before_views = list(self.workspace.view_order)
        mounted = self.window.page_render._extension_cards.get(pid_nocap)
        self.assertIsNotNone(mounted)
        find_slice_button(mounted[0]).click()
        nocap = record.instance.last_receipt
        self.assertFalse(nocap["ok"], nocap)
        self.assertEqual(nocap["status"], "rejected")
        self.assertEqual(nocap["code"], "undeclared_capability")
        self.assertIn("host_axis_slices", nocap["message"])
        self.assertEqual(nocap["registered"], 0)
        self.assertEqual(set(self.workspace.page_specs), before_pages)
        self.assertEqual(self.workspace.view_order, before_views)

    def test_reload_failure_restores_previous_and_old_button_is_stale(self):
        self.start_session()
        self.new_agent_host()
        pid = V7_FLOW_PLUGIN_ID
        self.project_host.store.create(
            pid, manifest=v7_flow_manifest(pid), files=v7_flow_files()
        )
        loaded = self.project_host.handlers()["load_project"]({
            "project_id": pid, "request_id": "reload-load",
        })
        self.assertTrue(loaded["ok"], loaded)
        record = self.manager.record(pid)
        self.assertTrue(record.ready, record.load_error)
        old_plugin = record.instance
        old_card = self.window.page_render._extension_cards.get(pid)
        self.assertIsNotNone(old_card)
        old_button = find_slice_button(old_card[0])
        self.assertTrue(self.session.plugin_in_trial(pid))

        failing_entry = V7_FLOW_ENTRY_SOURCE.replace(
            "    def create_panel(self, host):\n",
            "    def create_panel(self, host):\n        raise RuntimeError('panel boom')\n",
        )
        self.assertNotEqual(failing_entry, V7_FLOW_ENTRY_SOURCE)
        written = self.project_host.handlers()["write_project_file"]({
            "project_id": pid, "path": "entry.py", "content": failing_entry,
            "baseline": self.project_host.store.digest(pid, "entry.py"),
            "request_id": "reload-write",
        })
        self.assertTrue(written["ok"], written)

        reloaded = self.project_host.handlers()["reload_project"]({
            "project_id": pid, "request_id": "reload-1",
        })
        self.assertFalse(reloaded["ok"], reloaded)
        self.assertEqual(reloaded["status"], "failed")
        self.assertEqual(reloaded.get("trial_state"), "rolled_back")
        self.assertTrue(reloaded.get("restored_previous"))
        self.assertTrue(reloaded.get("retryable"))
        self.assertIn("恢复上一版", reloaded.get("message", ""))

        current = self.manager.record(pid)
        self.assertIsNotNone(current)
        self.assertTrue(current.ready, current.load_error)
        self.assertEqual(current.origin, "sandbox")
        self.assertIsNot(current.instance, old_plugin)
        new_plugin = current.instance
        new_card = self.window.page_render._extension_cards.get(pid)
        self.assertIsNotNone(new_card)
        new_button = find_slice_button(new_card[0])
        self.assertIsNot(new_button, old_button)
        self.assertTrue(self.session.plugin_in_trial(pid))

        self.workspace.activate_page(self.home_id)
        before_pages = set(self.workspace.page_specs)
        before_views = list(self.workspace.view_order)
        old_button.click()
        stale = old_plugin.last_receipt
        self.assertFalse(stale["ok"], stale)
        self.assertEqual(stale["status"], "rejected")
        self.assertEqual(stale["code"], "stale_instance")
        self.assertIsNone(new_plugin.last_receipt)
        self.assertIs(self.manager.record(pid).instance, new_plugin)
        self.assertEqual(set(self.workspace.page_specs), before_pages)
        self.assertEqual(self.workspace.view_order, before_views)
        self.assertEqual(self.window.page_render._extension_cards.get(pid)[0],
                         new_card[0])

        # The restored instance is still the current trial instance and responds.
        new_button.click()
        fresh = new_plugin.last_receipt
        self.assertTrue(fresh["ok"], fresh)
        self.assertTrue(fresh["trial"])
        self.assertEqual(fresh["registered"], 0)
        self.assertEqual(fresh["code"], "")
        self.assertEqual(set(self.workspace.page_specs), before_pages)

    def test_two_sessions_trial_conflict_asks_before_replacing(self):
        self.start_session()
        self.new_agent_host()
        pid = V7_FLOW_PLUGIN_ID
        self.project_host.store.create(
            pid, manifest=v7_flow_manifest(pid), files=v7_flow_files()
        )
        a, sid_a, transport_a = self.new_controller()
        self.assertEqual(a.set_work_mode("authoring"), True)
        transport_a.push(
            tool_reply("load_project", {"project_id": pid, "request_id": "a-load"},
                       cid="a1"),
            answer("A 已加载。"),
        )
        self.assertTrue(a.send("在 A 会话试用这个插件"))
        self.assertTrue(self.spin(
            lambda: a.snapshot()["state"] == "done", timeout=30.0
        ), a.snapshot())
        loaded_a = self.tool_entries(a, "load_project")[0]["result"]
        self.assertTrue(loaded_a["ok"], loaded_a)
        record = self.manager.record(pid)
        self.assertTrue(record.ready, record.load_error)
        active_instance = record.instance
        active_version = record.manifest.version
        self.assertTrue(self.session.plugin_in_trial(pid))
        occupancy_a = self.project_host.trial_occupancy(pid)
        self.assertTrue(occupancy_a.get("running"), occupancy_a)
        active_digest = occupancy_a.get("digest")
        self.assertTrue(active_digest)

        # Another session edits the same project: the content digest differs from
        # the running trial, so a second trial would replace the in-use version.
        changed = self.project_host.store.write(
            pid, "README.md", "# 另一个会话的修改\n",
            baseline=self.project_host.store.digest(pid, "README.md"),
        )
        self.assertTrue(changed.project_digest)
        new_digest = self.project_host.store.get(pid).digest
        self.assertNotEqual(new_digest, active_digest)

        b, sid_b, transport_b = self.new_controller()
        self.assertEqual(b.set_work_mode("authoring"), True)
        # Match Stage 4 conflict tests: skip B's first-load confirmation card so the
        # conflict gate itself is reached and must ask before executing.
        self.assertEqual(b.set_policy("always"), True)
        transport_b.push(
            tool_reply("load_project", {"project_id": pid, "request_id": "b-load"},
                       cid="b1"),
        )
        self.assertTrue(b.send("在 B 会话也试用这个插件"))
        self.assertTrue(self.spin(
            lambda: bool(self.open_choice_cards(self.events, sid_b)),
            timeout=20.0,
        ), self.events)
        cards = self.open_choice_cards(self.events, sid_b)
        card = cards[0]
        self.assertIn("另一个会话", card["prompt"])
        self.assertIn("试用", card["prompt"])
        self.assertIn("版本", card["prompt"])
        options = {item["id"] for item in card["options"]}
        self.assertEqual(options, {"apply", "decline"})
        self.assertEqual(len(self.tool_entries(b, "load_project")), 0)
        self.assertIs(self.manager.record(pid).instance, active_instance)
        self.assertEqual(self.manager.record(pid).manifest.version, active_version)
        self.assertEqual(self.project_host.trial_occupancy(pid).get("digest"),
                         active_digest)
        self.assertEqual(self.session.plugin_in_trial(pid), True)

        self.assertTrue(b.choice_action(card["id"], {"option": "decline"}))
        self.assertTrue(self.spin(
            lambda: len(self.tool_entries(b, "load_project")) >= 1, timeout=20.0
        ), b.snapshot())
        declined = self.tool_entries(b, "load_project")[0]["result"]
        self.assertFalse(declined["ok"], declined)
        self.assertEqual(declined["error_code"], "declined")
        self.assertIs(declined.get("executed"), False)
        self.assertIs(self.manager.record(pid).instance, active_instance)
        self.assertEqual(self.project_host.trial_occupancy(pid).get("digest"),
                         active_digest)
        self.assertEqual(self.project_host.store.get(pid).digest, new_digest)
        self.assertTrue(self.session.plugin_in_trial(pid))

        # The in-use trial instance is still live (its panel button responds as a
        # trial call rather than stale).
        self.workspace.activate_page(self.home_id)
        before_pages = set(self.workspace.page_specs)
        card_widget = self.window.page_render._extension_cards.get(pid)
        self.assertIsNotNone(card_widget)
        find_slice_button(card_widget[0]).click()
        receipt = active_instance.last_receipt
        self.assertTrue(receipt["ok"], receipt)
        self.assertTrue(receipt["trial"])
        self.assertEqual(receipt["registered"], 0)
        self.assertEqual(set(self.workspace.page_specs), before_pages)


class LegacyPluginCompatibilityTests(unittest.TestCase):
    """Requirement 3: API 1/2/3/5 plugins still load and lack API 7 methods."""

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="bandscope-v7-legacy-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.ext_root = self.root / "extensions"
        self.window = SimpleNamespace(
            page_render=SimpleNamespace(
                mount_extension_card=lambda *args, **kwargs: None,
                remove_extension_card=lambda *args, **kwargs: None,
                set_extension_card_visible=lambda *args, **kwargs: None,
            ),
            request_refresh=lambda *args, **kwargs: None,
            toast_manager=None,
            settings={},
        )

    def install_v1(self, plugin_id="legacy_v1_demo"):
        manifest = manifest_payload(
            plugin_id, name="旧版渲染插件", version="1.0.0", api_version=1,
            capabilities=["opacity_multiplier"],
        )
        archive = make_plugin_archive(
            self.ext_root / "staging" / f"{plugin_id}.bsplugin",
            manifest=manifest,
            entry_source=DEFAULT_ENTRY_SOURCE,
        )
        return install_synthetic(archive, root=self.ext_root, app_version=APP_VERSION)

    def test_legacy_api_1_2_3_5_plugins_still_load_without_axis_slice_method(self):
        self.install_v1()
        install_legacy_v2(self.ext_root)
        install_legacy_v3(self.ext_root)
        install_legacy_v5(self.ext_root)
        ids = {
            "legacy_v1_demo": 1,
            LEGACY_V2_ID: 2,
            LEGACY_V3_ID: 3,
            LEGACY_V5_ID: 5,
        }
        for plugin_id in ids:
            self.addCleanup(forget_plugin_modules, plugin_id)
        manager = PluginManager(root=self.ext_root)
        self.addCleanup(manager.shutdown)
        manager.startup()
        session = PluginSession(self.window, manager=manager)
        self.addCleanup(session.shutdown)

        for plugin_id, api_version in ids.items():
            with self.subTest(plugin_id=plugin_id, api_version=api_version):
                record = manager.record(plugin_id)
                self.assertIsNotNone(record)
                self.assertTrue(record.ready, record.load_error)
                self.assertEqual(record.origin, "installed")
                self.assertEqual(record.manifest.api_version, api_version)
                bridge = session.host_for(plugin_id)
                self.assertNotIsInstance(bridge, PluginHostV7)
                self.assertFalse(hasattr(bridge, "create_axis_slices"))
                self.assertTrue(hasattr(bridge, "context"))
                self.assertEqual(session.plugin_lifecycle(plugin_id)[0], "running")

        v3 = manager.record(LEGACY_V3_ID)
        actions = v3.instance.integration_actions()
        self.assertEqual([getattr(item, "action_id", "") for item in actions],
                         ["demo"])
        v5 = manager.record(LEGACY_V5_ID)
        self.assertIsNone(v5.instance.opacity_multiplier(None))

        verdict = compat.evaluate_compatibility(
            name="已移除接口", requires_app=APP_VERSION, api_version=4,
            capabilities=["opacity_multiplier"], app_version=APP_VERSION,
        )
        self.assertFalse(verdict.ok)
        self.assertIn("接口版本 4", verdict.reason)


class InstalledSliceAcceptanceTests(RealWindowCase):
    def test_installed_button_creates_three_slices_matching_builtin_and_view_result(self):
        manager, session = self.start_session(
            install=lambda root: install_flow_v7(root)
        )
        pid = V7_FLOW_PLUGIN_ID
        record = manager.record(pid)
        self.assertTrue(record.ready, record.load_error)
        self.assertEqual(record.origin, "installed")
        self.assertFalse(session.plugin_in_trial(pid))
        self.assertIsNotNone(record.manifest.capabilities)
        self.assertIn("host_axis_slices", record.manifest.capabilities)
        self.assertEqual(record.manifest.api_version, 7)

        self.window.timeline_bar.set_rotation_angle(30.0)
        self.window.on_rotation_angle_changed()
        self.workspace.activate_page(self.home_id)
        # Match the host path: persist active page state before freezing the source.
        self.window._persist_active_page_state()
        home_spec = self.workspace.page_by_id(self.home_id)
        self.assertEqual(home_spec.page_kind, "home")
        home_title = home_spec.title
        expected = {}
        for plane, axis_index in (("xy", 2), ("xz", 1), ("yz", 0)):
            built = self.window._build_canvas_axis_slice_spec(home_spec, axis_index)
            self.assertIsNotNone(built, plane)
            expected[plane] = built

        mounted = self.window.page_render._extension_cards.get(pid)
        self.assertIsNotNone(mounted)
        button = find_slice_button(mounted[0])
        plugin = record.instance
        self.assertIs(plugin.button, button)
        before_pages = set(self.workspace.page_specs)
        before_views = list(self.workspace.view_order)
        self.assertLessEqual(len(before_views) + 3, 6)

        button.click()
        receipt = plugin.last_receipt
        self.assertTrue(receipt["ok"], receipt)
        self.assertFalse(receipt["trial"])
        self.assertEqual(receipt["status"], "succeeded")
        self.assertEqual(receipt["code"], "")
        self.assertEqual(receipt["source_page_id"], self.home_id)
        self.assertEqual(receipt["plugin_id"], pid)
        self.assertEqual(receipt["registered"], 3)
        self.assertEqual(receipt["failed_planes"], [])
        self.assertEqual([item["plane"] for item in receipt["slices"]],
                         ["xy", "xz", "yz"])
        self.assertEqual(receipt["completed_planes"], ["xy", "xz", "yz"])
        self.assertEqual(len(receipt["slices"]), 3)

        new_pages = set(self.workspace.page_specs) - before_pages
        self.assertEqual(len(new_pages), 3)
        self.assertEqual(new_pages,
                         {item["page_id"] for item in receipt["slices"]})
        self.assertEqual(self.window.source_manager.active_id, self.source_id)
        self.assertEqual(self.window.source_manager.owner_of(self.home_id),
                         self.source_id)
        source_after = self.workspace.page_by_id(self.home_id)
        self.assertIsNotNone(source_after)
        self.assertEqual(source_after.page_kind, "home")
        self.assertEqual(source_after.title, home_title)
        self.assertEqual(len(self.workspace.view_order), len(before_views) + 3)

        snapshots = []
        for item, axis_index in zip(receipt["slices"], (2, 1, 0)):
            plane = item["plane"]
            with self.subTest(plane=plane):
                self.assertTrue(item["registered"])
                self.assertTrue(item["view_opened"])
                self.assertTrue(item["view_id"])
                page_id = item["page_id"]
                self.assertIn(page_id, new_pages)
                self.assertEqual(self.window.source_manager.owner_of(page_id),
                                 self.source_id)
                self.assertEqual(self.workspace.view_for_page(page_id),
                                 item["view_id"])
                spec = self.workspace.page_by_id(page_id)
                built = expected[plane]
                self.assertEqual(spec.page_kind, "axis_integral")
                self.assertEqual(spec.source_page_id, self.home_id)
                self.assertEqual(spec.source_title, home_title)
                self.assertEqual(spec.title, built.title)
                self.assertEqual(spec.title, item["title"])
                self.assertEqual(spec.params["axis_index"], axis_index)
                self.assertEqual(spec.params, built.params)
                self.assertEqual(spec.params["axis_index"],
                                 built.params["axis_index"])
                self.assertEqual(spec.params["low"], built.params["low"])
                self.assertEqual(spec.params["up"], built.params["up"])
                self.assertEqual(spec.params["mid"], built.params["mid"])
                self.assertEqual(spec.params["axis_domain"],
                                 built.params["axis_domain"])
                self.assertEqual(spec.params["axis_interval"],
                                 built.params["axis_interval"])
                self.assertEqual(spec.params["3d_source_page_id"], self.home_id)

                snapshot = copy.deepcopy(spec.params["source_3d"])
                self.assertEqual(snapshot, built.params["source_3d"])
                self.assertEqual(snapshot["rotation_angle"], 30.0)
                self.assertEqual(snapshot["cache_page_id"], self.home_id)
                self.assertEqual(snapshot["page_kind"], "home")
                self.assertIn("clip_ranges", snapshot["params"])
                self.assertIn("time_interval", snapshot["params"])
                snapshots.append(snapshot)

                context = axis_context(self.window, spec)
                built_context = axis_context(self.window, built)
                self.assertIsNotNone(context)
                self.assertIsNotNone(built_context)
                np.testing.assert_allclose(
                    context["data"], built_context["data"],
                    rtol=1e-9, atol=1e-9, equal_nan=True,
                )
                self.assertEqual(set(context["coords"]), set(built_context["coords"]))
                for key in context["coords"]:
                    np.testing.assert_allclose(
                        np.asarray(context["coords"][key], dtype=np.float64),
                        np.asarray(built_context["coords"][key], dtype=np.float64),
                        rtol=1e-9, atol=1e-9, equal_nan=True,
                    )
                for key in (
                    "view", "slice_info", "integral_params", "plot_axes",
                    "plot_logical_bounds", "rotation_angle", "crop_rect",
                ):
                    self.assertEqual(context.get(key), built_context.get(key), key)
                self.assertEqual(context["rotation_angle"], 30.0)
                self.assertEqual(context["slice_info"]["axis"], axis_index)
                self.assertEqual(
                    context["integral_params"]["time_interval"],
                    built_context["integral_params"]["time_interval"],
                )

        self.assertEqual(snapshots[0], snapshots[1])
        self.assertEqual(snapshots[1], snapshots[2])

        # "查看结果" entry: a show=False registration keeps the main view unchanged;
        # opening the result only switches when the entry is clicked.
        self.workspace.activate_page(self.home_id)
        pages_before_background = set(self.workspace.page_specs)
        views_before_background = list(self.workspace.view_order)
        background = plugin.create_slices(show=False)
        self.assertTrue(background["ok"], background)
        self.assertEqual(background["registered"], 3)
        self.assertTrue(all(not item["view_opened"] for item in background["slices"]))
        self.assertEqual(self.workspace.current_spec().page_id, self.home_id)
        self.assertEqual(self.workspace.view_order, views_before_background)
        self.assertEqual(len(set(self.workspace.page_specs) - pages_before_background), 3)
        background_page = background["slices"][0]["page_id"]
        self.assertIsNone(self.workspace.view_for_page(background_page))
        self.assertEqual(self.workspace.current_spec().page_id, self.home_id)

        config = FakeConfig(self.base / "open-result-config")
        opener = TaskController(
            self.window, config, clock=FakeClock(), transport=ScriptedTransport()
        )
        self.addCleanup(opener.close)
        self.assertTrue(opener.open_result(background_page))
        self.assertEqual(self.workspace.current_spec().page_id, background_page)
        self.assertIsNotNone(self.workspace.view_for_page(background_page))

        # Triggering from a non-current display page is rejected without switching
        # the main view or adding pages.
        current_page = self.workspace.current_spec().page_id
        pages_before_reject = set(self.workspace.page_specs)
        views_before_reject = list(self.workspace.view_order)
        rejected = plugin.create_slices(self.home_id, show=False)
        self.assertFalse(rejected["ok"], rejected)
        self.assertEqual(rejected["status"], "rejected")
        self.assertEqual(rejected["code"], "not_current_page")
        self.assertEqual(self.workspace.current_spec().page_id, current_page)
        self.assertEqual(set(self.workspace.page_specs), pages_before_reject)
        self.assertEqual(self.workspace.view_order, views_before_reject)
        self.assertEqual(rejected["registered"], 0)

        rejected_2d = plugin.create_slices(show=False)
        self.assertFalse(rejected_2d["ok"], rejected_2d)
        self.assertEqual(rejected_2d["code"], "not_3d_page")
        self.assertEqual(self.workspace.current_spec().page_id, current_page)
        self.assertEqual(set(self.workspace.page_specs), pages_before_reject)
        self.assertEqual(self.workspace.view_order, views_before_reject)


if __name__ == "__main__":
    unittest.main()
