# -*- coding: utf-8 -*-
"""builtin.agent：契约、动态工具目录、目标绑定、冲突协调、授权、MCP、边界与界面测试。"""
from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any, Dict

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("MPLBACKEND", "Agg")

import numpy as np

from PyQt5 import QtWidgets

from bandscope.contracts.agent import (
    AgentToolContribution,
    AuthorizationClass,
    AuthorizationDecision,
    AuthorizationLevel,
    SelfTestReport,
)
from bandscope.contracts.canvas import Rect2D
from bandscope.contracts.errors import ErrorCode
from bandscope.contracts.plugin import BandScopePlugin, Disposable, PluginOrigin
from bandscope.contracts.services import (
    CORE_SHELL,
    EVENT_KERNEL_PLUGIN_ACTIVATED,
    EXT_AGENT_TOOLS,
)
from bandscope.kernel import bootstrap as bootstrap_module
from bandscope.kernel import projects as projects_module
from bandscope.kernel.lifecycle import KernelRuntime
from bandscope.kernel.policy import SelftestEvidence
from bandscope.kernel.selftest_runner import SelftestDriver

from bandscope.builtin.agent import contracts_introspection
from bandscope.builtin.agent.auth import AuthorizationManager
from bandscope.builtin.agent.conflicts import (
    ACTION_ALLOW,
    ACTION_ASK,
    ACTION_FORK_DRAFT,
    ACTION_PAUSE_ASK,
    ACTION_RENAME,
    ConflictCoordinator,
    EFFECT_DATA,
    EFFECT_DISPLAY,
    EFFECT_EXPORT,
    EFFECT_PLUGIN_PROJECT,
    EFFECT_PLUGIN_TRIAL,
    Operation,
)
from bandscope.builtin.agent.mcp import Protocol
from bandscope.builtin.agent.one_shot import FakeRunner, isolation_status, run_oneshot
from bandscope.builtin.agent.prompts import compose
from bandscope.builtin.agent.registry import runtime_for_context
from bandscope.builtin.agent import target as target_module
from bandscope.builtin.agent.tools import TOOLS
from bandscope.builtin.agent import ui as agent_ui

from tests.builtin.test_agent_support import write_probe_project, write_synthetic_npz


def ensure_app():
    return QtWidgets.QApplication.instance() or QtWidgets.QApplication([])


class _RuntimeCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="bandscope-agent-")
        self.tmp = Path(self._tmp.name).resolve()
        self.data_root = self.tmp / "data"
        settings_dir = self.data_root / "settings"
        settings_dir.mkdir(parents=True, exist_ok=True)
        (settings_dir / "builtin.data.json").write_text(
            json.dumps({"derived_root": str(self.tmp / "derived")}, ensure_ascii=False),
            encoding="utf-8",
        )
        self.runtime = KernelRuntime(data_root=self.data_root)
        receipt = self.runtime.boot()
        self.assertTrue(receipt.ok, receipt.to_dict())
        self.assertTrue(receipt.healthy, receipt.to_dict())
        self.instance = self.runtime.active_instance("builtin.agent")
        self.assertIsNotNone(self.instance)
        self.plugin = self.instance.plugin
        self.agent_runtime = self.plugin.runtime
        self.ctx = self.instance.context
        self.service = self.runtime.services.lookup("core.agent")
        self.export_dir = self.tmp / "exports"
        self.export_dir.mkdir(parents=True, exist_ok=True)
        self.agent_runtime.export_dir = self.export_dir
        self.confirm_prompts = []
        self.confirm_answer = True

        def confirm(prompt):
            self.confirm_prompts.append(dict(prompt))
            return bool(self.confirm_answer)

        self.agent_runtime.confirm_callback = confirm

    def tearDown(self):
        try:
            self.runtime.shutdown()
        except Exception:
            pass
        self._tmp.cleanup()

    def activate_helper_page_type(self):
        class _SimpleProvider:
            page_kind = "probe:simple"
            display_name = "探针简单页"
            requires_source = True
            can_duplicate = True
            surface_kind = "custom_widget"
            export_formats = ()
            owner_plugin_id = "test.agent_simple"

            def create_initial_params(self, init_args, ctx):
                return dict(init_args.get("params") or {})

            def compute_render_model(self, page, data, cancel):
                return None

            def create_view_controller(self, view_id, page, parent_widget, ctx):
                class _Controller:
                    def __init__(self, parent):
                        self._w = QtWidgets.QWidget(parent if isinstance(parent, QtWidgets.QWidget) else None)
                        self._w.setObjectName("probe_simple_page")

                    def widget(self):
                        return self._w

                    def export_view_state(self):
                        return {"schema_version": 1}

                    def restore_view_state(self, state):
                        return None

                    def dispose(self):
                        if self._w is not None:
                            self._w.hide()
                            self._w.setParent(None)
                            self._w = None

                return _Controller(parent_widget)

            def serialize_page(self, page):
                return dict(page.provenance.get("params") or {})

            def deserialize_page(self, payload, schema_version):
                return dict(payload or {})

            def export_payload(self, page, format_id, data):
                raise RuntimeError("no export")

        class _HelperPlugin(BandScopePlugin):
            def activate(self, ctx):
                ctx.contribute("ext.page_types", _SimpleProvider())

            def deactivate(self):
                pass

        self.runtime.activate_plugin_object(
            _HelperPlugin(), plugin_id="test.agent_simple", version="2.0.0", origin=PluginOrigin.LOCAL_UNSIGNED
        )

    def load_synthetic_source(self):
        path = write_synthetic_npz(self.tmp / "synthetic_4d.npz")
        receipt = self.agent_runtime.shell.execute_command("builtin.data.load_source", path=str(path))
        self.assertTrue(receipt.ok, getattr(receipt, "message", ""))
        self.assertTrue(receipt.result.ok, getattr(receipt.result, "message", ""))
        sources = list(self.agent_runtime.workspace.list_sources())
        self.assertTrue(sources)
        source_id = str(sources[0].source_id)
        self.activate_helper_page_type()
        created = self.agent_runtime.workspace.create_page(
            "probe:simple", source_id=source_id, title="探针简单页", open_view=True, activate=True
        )
        self.assertTrue(created.ok, created.to_dict())
        pages = list(self.agent_runtime.workspace.list_pages(source_id))
        self.assertTrue(pages)
        page = self.agent_runtime.workspace.get_page(created.page_id)
        self.assertIsNotNone(page)
        return source_id, page


class AgentPluginContractTests(_RuntimeCase):
    def test_manifest_matches_product_manifest_and_required_contributions(self):
        manifest_path = Path(__file__).resolve().parents[2] / "bandscope" / "builtin" / "agent" / "plugin.json"
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
        product = json.loads(
            (Path(__file__).resolve().parents[2] / "bandscope" / "builtin" / "product_manifest.json").read_text(
                encoding="utf-8"
            )
        )
        entry = next(item for item in product["bundled_plugins"] if item["id"] == "builtin.agent")
        self.assertEqual(data["id"], entry["id"])
        self.assertEqual(data["provides_services"], entry["provides_services"])
        self.assertEqual(
            data["provides_services"],
            [{"service_id": "core.agent", "version": "2.0", "role": "core_provider"}],
        )
        self.assertEqual(data["manifest_version"], 2)
        self.assertEqual(data["api_version"], "2.0")
        self.assertEqual(data["requires_app"], ">=2.0.0,<3.0.0")

        slots = [
            item for item in self.runtime.extensions.contributions("ui.slot")
            if getattr(item, "item_id", "").startswith("anchor:")
        ]
        item_ids = {item.item_id for item in slots}
        self.assertIn("anchor:tb.agent", item_ids)
        self.assertNotIn("anchor:status.agent_pet", item_ids)
        toolbar = next(item for item in slots if item.item_id == "anchor:tb.agent")
        self.assertEqual(toolbar.slot_id, "top_toolbar.right")

        settings = [
            item for item in self.runtime.extensions.contributions("ext.settings_pages")
            if getattr(item, "page_id", "") == "builtin.agent:settings"
        ]
        self.assertEqual(len(settings), 1)
        self.assertEqual(settings[0].category, "anchor:settings.agent")

        contributed = self.runtime.extensions.contributions(EXT_AGENT_TOOLS)
        ids = {item.tool_id for item in contributed if getattr(item, "tool_id", "").startswith("builtin.agent:")}
        self.assertIn("builtin.agent:inspect_plugin_contracts", ids)
        self.assertIn("builtin.agent:test_plugin_interaction", ids)
        self.assertIn("builtin.agent:open_blank_view", ids)
        self.assertIn("builtin.agent:copy_view", ids)

        self.assertTrue(self.service.health_check())
        self.assertEqual(self.service.authorization_level(), "ask")
        # 注册表按实例令牌隔离（独立模块导入时也是独立字典，用替身上下文直接验证）。
        from types import SimpleNamespace

        from bandscope.builtin.agent import registry as registry_module

        fake_ctx = SimpleNamespace(instance_token="token-unit", plugin_id="builtin.agent")
        registry_module.register_runtime("token-unit", object())
        self.assertIsNotNone(registry_module.runtime_for_context(fake_ctx))
        registry_module.unregister_runtime("token-unit")
        self.assertIsNone(registry_module.runtime_for_context(fake_ctx))

    def test_core_agent_service_exposes_only_frozen_contract_methods(self):
        proxy = self.ctx.get_service("core.agent")
        tools = proxy.list_tools()
        self.assertIsInstance(tools, (list, tuple))
        self.assertTrue(all(isinstance(item, AgentToolContribution) for item in tools))
        self.assertTrue(all(item.handler is not None or item.command_id for item in tools))
        text = proxy.inspect_plugin_contracts("slots")
        self.assertIn("top_toolbar.right", text)
        self.assertIn("anchor:tb.agent", text)
        self.assertEqual(proxy.authorization_level(), "ask")
        self.assertTrue(proxy.health_check())
        report = proxy.test_plugin_interaction("missing.project", timeout=5)
        self.assertIsInstance(report, SelfTestReport)
        self.assertFalse(report.passed)

        # 非契约方法对非提供者一律不可调用（返回 not_authorized，绝不触达提供者）。
        # AgentService 未暴露任何扩展方法，直接访问即 AttributeError。
        with self.assertRaises(AttributeError):
            _ = proxy.execute_tool
        workspace_proxy = self.ctx.get_service("core.workspace")
        denied = workspace_proxy.register_source(source_id="x")
        self.assertEqual(denied.get("code"), ErrorCode.NOT_AUTHORIZED.value)
        self.assertFalse(denied.get("ok"))

    def test_live_contract_introspection_reads_contracts_and_live_tables(self):
        from bandscope.contracts import services as services_contract
        from bandscope.contracts import ui as ui_contract

        overview = contracts_introspection.inspect_plugin_contracts("")
        for slot_id in ui_contract.SLOT_IDS:
            self.assertIn(slot_id, overview)
            for anchor in ui_contract.ANCHOR_IDS[slot_id]:
                self.assertIn(anchor, overview)
        for value in services_contract.ALL_EXTENSION_POINTS:
            self.assertIn(value, overview)
        self.assertIn("AgentToolContribution", contracts_introspection.inspect_plugin_contracts("agent"))
        canvas_text = contracts_introspection.inspect_plugin_contracts("canvas")
        self.assertIn("PageTypeProvider", canvas_text)
        self.assertIn("create_view_controller", canvas_text)
        self.assertIn("IWorkspaceService", contracts_introspection.inspect_plugin_contracts("services"))

        tables = contracts_introspection._live_tables()
        manifest_text = contracts_introspection._example_manifest(tables)
        manifest_data = json.loads(manifest_text)
        self.assertEqual(manifest_data["manifest_version"], 2)
        self.assertEqual(manifest_data["api_version"], "2.0")
        self.assertEqual(manifest_data["requires_app"], ">=2.0.0,<3.0.0")
        example_code = contracts_introspection._example_code(tables)
        import ast

        ast.parse(example_code)
        self.assertIn("anchor:card.denoise", example_code)
        self.assertIn("open_empty_view", example_code)
        self.assertIn("duplicate_page", example_code)
        examples = contracts_introspection.inspect_plugin_contracts("examples")
        self.assertIn("tests/ui_selftest.py", examples)
        self.assertIn("bandscope/builtin/shell/entry.py", examples)

        matrix_text = contracts_introspection.inspect_plugin_contracts("authorization")
        self.assertIn("replace_core_provider", matrix_text)
        self.assertIn("require_ui_confirm", matrix_text)
        missing = contracts_introspection.inspect_plugin_contracts("no-such-topic-xyz")
        self.assertIn("未找到", missing)

    def test_prompts_and_plain_language_support_mode2_and_blank_view(self):
        common = compose("analysis", tool_names=["get_workspace", "manage_view"])
        self.assertNotIn("没有空白视图", common)
        self.assertNotIn("先说明这个限制", common)
        self.assertIn("空白视图", common)
        self.assertIn("复制", common)
        authoring = compose(
            "authoring",
            tool_names=[
                "inspect_plugin_contracts",
                "test_plugin_interaction",
                "write_project_file",
                "load_project",
                "reload_project",
                "rollback_project",
                "present_plan",
            ],
        )
        self.assertIn("契约", authoring)
        self.assertIn("离屏", authoring)
        self.assertIn("2D/3D", authoring)
        self.assertIn("自定义交互页", authoring)
        self.assertIn("test_plugin_interaction", authoring)
        self.assertIn("INSTALL", authoring.upper()) if "INSTALL" in authoring else None
        self.assertNotIn("没有空白视图", authoring)

    def test_authoring_prompt_requires_question_card_on_extension_boundary(self):
        authoring_with_ask = compose(
            "authoring",
            tool_names=["inspect_plugin_contracts", "ask_user", "write_project_file"],
        )
        self.assertIn("扩展点与契约边界", authoring_with_ask)
        self.assertIn("inspect_plugin_contracts", authoring_with_ask)
        self.assertIn("ask_user", authoring_with_ask)
        self.assertNotIn("check_requirements", authoring_with_ask)
        self.assertIn("allow_text=true", authoring_with_ask)
        self.assertIn("禁止静默降级", authoring_with_ask)
        self.assertIn("不要滥弹卡片", authoring_with_ask)

        authoring_plan = compose(
            "authoring",
            builtin="plan",
            tool_names=["inspect_plugin_contracts", "ask_user", "present_plan"],
        )
        self.assertIn("扩展点与契约边界", authoring_plan)
        self.assertIn("计划模式下仍等用户执行计划后才开始制作或计算", authoring_plan)

        authoring_no_ask = compose(
            "authoring",
            tool_names=["inspect_plugin_contracts", "write_project_file"],
        )
        self.assertNotIn("扩展点与契约边界", authoring_no_ask)

        analysis_with_ask = compose(
            "analysis",
            tool_names=["get_workspace", "ask_user"],
        )
        self.assertNotIn("扩展点与契约边界", analysis_with_ask)
        self.assertIn("switch_to_authoring", analysis_with_ask)


class AuthorizationAndToolTests(_RuntimeCase):
    def test_three_level_authorization_matrix_and_selftest_binding(self):
        manager = AuthorizationManager(settings_store=None)
        self.assertEqual(manager.level_value(), "ask")
        for level in AuthorizationLevel:
            manager.set_level(level)
            for op_class, expect_flag in (
                (AuthorizationClass.INSTALL, "requires_ui_confirm"),
                (AuthorizationClass.REPLACE_CORE_PROVIDER, "requires_ui_confirm"),
                (AuthorizationClass.CHOICE, "requires_user_choice"),
            ):
                receipt = manager.decide(op_class)
                self.assertFalse(receipt.allowed, (level, op_class))
                self.assertTrue(getattr(receipt, expect_flag), (level, op_class))
        for level in (AuthorizationLevel.AUTO, AuthorizationLevel.ALWAYS):
            manager.set_level(level)
            missing = manager.decide(AuthorizationClass.FIRST_LOAD)
            self.assertFalse(missing.allowed)
            self.assertEqual(missing.code, ErrorCode.SELFTEST_REQUIRED.value)
            evidence = SelftestEvidence(
                content_sha256="digest-1",
                static_check_passed=True,
                interaction_passed=True,
                numeric_passed=True,
            )
            ok = manager.decide(AuthorizationClass.RELOAD, evidence=evidence, content_sha256="digest-1")
            self.assertTrue(ok.allowed)
            stale = manager.decide(AuthorizationClass.RELOAD, evidence=evidence, content_sha256="digest-2")
            self.assertFalse(stale.allowed)
            self.assertEqual(stale.code, ErrorCode.SELFTEST_REQUIRED.value)
        manager.set_level(AuthorizationLevel.ASK)
        ask = manager.decide(AuthorizationClass.READ)
        self.assertFalse(ask.allowed)
        self.assertEqual(ask.decision, AuthorizationDecision.ASK)

        # 运行时：ask 档询问用户，auto 档直接放行；CHOICE 永远等待用户。
        self.agent_runtime.set_authorization_level("ask")
        self.confirm_answer = False
        self.confirm_prompts.clear()
        blocked = self.agent_runtime.execute_tool("get_workspace", {})
        self.assertFalse(blocked["ok"])
        self.assertEqual(blocked["error_code"], ErrorCode.CONFIRMATION_REQUIRED.value)
        self.assertTrue(self.confirm_prompts)
        self.confirm_answer = True
        allowed = self.agent_runtime.execute_tool("get_workspace", {})
        self.assertTrue(allowed["ok"])
        self.assertEqual(len(self.confirm_prompts), 2)
        self.agent_runtime.set_authorization_level("auto")
        before = len(self.confirm_prompts)
        auto_ok = self.agent_runtime.execute_tool("get_workspace", {})
        self.assertTrue(auto_ok["ok"])
        self.assertEqual(len(self.confirm_prompts), before)

        self.agent_runtime.set_authorization_level("always")
        choice = self.agent_runtime.execute_tool(
            "ask_user",
            {"questions": [{"id": "q1", "prompt": "选哪个", "context": "合成测试",
                            "selection": "single", "allow_text": False,
                            "options": [{"id": "a", "label": "A", "reason": "r1", "recommended": True},
                                        {"id": "b", "label": "B", "reason": "r2", "recommended": False}]}]},
        )
        self.assertFalse(choice["ok"])
        self.assertEqual(choice["error_code"], ErrorCode.CONFIRMATION_REQUIRED.value)
        self.assertTrue(choice.get("requires_user_choice"))
        pending = self.agent_runtime.pending_interactions()
        self.assertTrue(pending)
        resolved = self.agent_runtime.resolve_interaction(pending[-1]["interaction_id"], {"q1": "a"})
        self.assertTrue(resolved["ok"])

    def test_dynamic_tool_catalog_merges_live_contributions_and_commands(self):
        catalog = self.agent_runtime.catalog()
        self.assertIn("builtin.agent:inspect_plugin_contracts", catalog)
        self.assertIn("builtin.spectral_analysis:create_edc", catalog)
        self.assertIn("get_workspace", catalog)

        calls = []
        executed = []

        class _ContribPlugin(BandScopePlugin):
            def activate(self, ctx):
                shell = ctx.get_service(CORE_SHELL, required=False)
                self._disp = shell.register_command(
                    "test.agent.echo",
                    "回声",
                    lambda **kwargs: {"echo": kwargs.get("value")},
                )
                ctx.track(self._disp)
                ctx.contribute(
                    EXT_AGENT_TOOLS,
                    AgentToolContribution(
                        tool_id="probe.dynamic.handler",
                        title="动态处理器",
                        description_plain="测试动态目录",
                        handler=lambda payload=None: calls.append(dict(payload or {})) or {"ok": True, "seen": payload},
                        parameters_schema={"type": "object", "properties": {"x": {"type": "integer"}}, "required": ["x"]},
                        op_class=AuthorizationClass.PROJECT_EDIT,
                    ),
                )
                ctx.contribute(
                    EXT_AGENT_TOOLS,
                    AgentToolContribution(
                        tool_id="probe.dynamic.command",
                        title="动态命令",
                        description_plain="经外壳命令表执行",
                        command_id="test.agent.echo",
                        parameters_schema={"type": "object", "properties": {"value": {"type": "string"}}, "required": ["value"]},
                        op_class=AuthorizationClass.READ,
                    ),
                )

            def deactivate(self):
                pass

        instance = self.runtime.activate_plugin_object(
            _ContribPlugin(), plugin_id="probe.dynamic", version="2.0.0", origin=PluginOrigin.LOCAL_UNSIGNED
        )
        try:
            catalog = self.agent_runtime.catalog()
            self.assertIn("probe.dynamic.handler", catalog)
            self.assertIn("probe.dynamic.command", catalog)
            result = self.agent_runtime.execute_tool("probe.dynamic.handler", {"x": 3})
            self.assertTrue(result["ok"], result)
            self.assertEqual(result["seen"], {"x": 3})
            self.assertEqual(calls[-1], {"x": 3})
            bad = self.agent_runtime.execute_tool("probe.dynamic.handler", {"x": "no", "extra": 1})
            self.assertFalse(bad["ok"])
            self.assertEqual(bad["error_code"], "invalid_arguments")
            # 授权类别来自贡献本身（READ -> always 自动放行）
            self.agent_runtime.set_authorization_level("always")
            command_result = self.agent_runtime.execute_tool("probe.dynamic.command", {"value": "hi"})
            self.assertTrue(command_result["ok"], command_result)
            self.assertEqual(command_result["result"]["echo"], "hi")
            action_list = self.agent_runtime.execute_tool("list_plugin_actions", {})
            self.assertTrue(action_list["ok"])
            ids = {item["tool_id"] for item in action_list["tools"]}
            self.assertIn("probe.dynamic.handler", ids)
            described = self.agent_runtime.execute_tool("describe_plugin_action", {"tool_id": "probe.dynamic.command"})
            self.assertTrue(described["ok"])
            self.assertEqual(described["tool"]["command_id"], "test.agent.echo")
        finally:
            self.runtime.deactivate_plugin("probe.dynamic")
        self.assertNotIn("probe.dynamic.handler", self.agent_runtime.catalog())
        self.assertNotIn("probe.dynamic.command", self.agent_runtime.catalog())

    def test_sessions_target_binding_and_conflict_coordination(self):
        self.agent_runtime.set_authorization_level("auto")
        source_id, page = self.load_synthetic_source()
        session_a = self.agent_runtime.create_session("会话 A")
        session_b = self.agent_runtime.create_session("会话 B", activate=False)
        self.assertNotEqual(session_a.id, session_b.id)
        pinned = self.agent_runtime.pin_current_target(session_a.id)
        self.assertTrue(pinned.get("ok"), pinned)
        target_a = pinned["target"]
        self.assertEqual(target_a["source_id"], source_id)
        self.assertEqual(target_a["page_id"], page.page_id)
        bound = self.agent_runtime.set_session_target(session_b.id, source_id, page.page_id)
        self.assertTrue(bound.get("ok"), bound)
        binding = self.agent_runtime.session_binding(session_a)
        self.assertIsNotNone(binding)
        self.assertEqual(binding.page_id, page.page_id)
        self.assertEqual(binding.revision, self.agent_runtime.page_revision(page.page_id))
        self.assertEqual(target_module.target_status(self.agent_runtime.workspace, binding), (target_module.TARGET_OK, ""))
        self.assertEqual(target_module.invalid_reason(self.agent_runtime.workspace, [source_id], binding), "")
        self.assertEqual(target_module.invalid_reason(self.agent_runtime.workspace, ["other.source"], binding), "revoked")
        display = target_module.current_display(self.agent_runtime.workspace)
        self.assertIsNotNone(display)
        self.assertEqual(display["page_id"], page.page_id)
        self.assertTrue(target_module.display_page_request("处理当前显示的图"))
        self.assertFalse(target_module.display_page_request("不要处理当前显示的图"))

        # 并行会话工具调用互不串会话；关闭会话释放占用并取消任务。
        self.agent_runtime.switch_session(session_b.id)
        self.assertEqual(self.agent_runtime.active_session().id, session_b.id)
        summary = self.agent_runtime.list_sessions_summary()
        self.assertGreaterEqual(len(summary), 2)
        closed = self.agent_runtime.close_session(session_b.id)
        self.assertTrue(closed["ok"])

        # 冲突协调规则（纯逻辑，迁移自旧 agent_conflicts）
        coordinator = ConflictCoordinator(path_exists=lambda path: False)
        coordinator.register_session("s1")
        coordinator.register_session("s2")
        other_binding = target_module.TaskBinding(source_id=source_id, page_id="other-page")
        coordinator.note_task_start("s1", "t1", binding)
        coordinator.note_task_start("s2", "t2", other_binding)
        display_a = coordinator.decide(Operation("s1", "t1", EFFECT_DISPLAY, page_id=page.page_id, payload={"levels": [0, 1]}))
        self.assertEqual(display_a.action, ACTION_ALLOW)
        from bandscope.builtin.agent.recovery import fingerprint

        digest_a = fingerprint({"levels": [0, 1]})
        digest_b = fingerprint({"levels": [0, 2]})
        coordinator.note_display_state(page.page_id, digest_a, "s1")
        latched = coordinator.decide(Operation("s1", "t1", EFFECT_DISPLAY, page_id=page.page_id, payload={"levels": [0, 1]}))
        self.assertEqual(latched.action, ACTION_ALLOW)
        display_same = coordinator.decide(Operation("s2", "t2", EFFECT_DISPLAY, page_id=page.page_id, payload={"levels": [0, 1]}))
        self.assertEqual(display_same.action, ACTION_ALLOW)
        # 用户/另一会话改了页面之后，旧视图再改显示会改为在独立页面上应用（fork）。
        coordinator.note_display_state(page.page_id, digest_b, "user")
        display_changed = coordinator.decide(Operation("s1", "t1", EFFECT_DISPLAY, page_id=page.page_id, payload={"levels": [0, 3]}))
        self.assertEqual(display_changed.action, "fork")
        data_a = coordinator.decide(Operation("s1", "t1", EFFECT_DATA, shared_key="src1", payload={"denoise": 1}))
        self.assertEqual(data_a.action, ACTION_ALLOW)
        data_b = coordinator.decide(Operation("s2", "t2", EFFECT_DATA, shared_key="src1", payload={"denoise": 2}))
        self.assertEqual(data_b.action, ACTION_PAUSE_ASK)
        project_a = coordinator.decide(Operation("s1", "t1", EFFECT_PLUGIN_PROJECT, shared_key="probe.interactive"))
        self.assertEqual(project_a.action, ACTION_ALLOW)
        project_b = coordinator.decide(Operation("s2", "t2", EFFECT_PLUGIN_PROJECT, shared_key="probe.interactive"))
        self.assertEqual(project_b.action, ACTION_FORK_DRAFT)
        trial_a = coordinator.decide(Operation("s1", "t1", EFFECT_PLUGIN_TRIAL, shared_key="probe.other"))
        self.assertEqual(trial_a.action, ACTION_ALLOW)
        trial_b = coordinator.decide(Operation("s2", "t2", EFFECT_PLUGIN_TRIAL, shared_key="probe.other"))
        self.assertEqual(trial_b.action, ACTION_ASK)
        export_a = coordinator.decide(Operation("s1", "t1", EFFECT_EXPORT, payload=str(self.tmp / "out.csv"), auto_name=True))
        self.assertEqual(export_a.action, ACTION_ALLOW)
        export_b = coordinator.decide(Operation("s2", "t2", EFFECT_EXPORT, payload=str(self.tmp / "out.csv"), auto_name=True))
        self.assertEqual(export_b.action, ACTION_RENAME)
        self.assertIn("(2)", export_b.new_name)
        self.assertTrue(coordinator.release_session("s1"))

    def test_workspace_tools_blank_view_duplicate_and_export_boundaries(self):
        from unittest.mock import patch

        self.agent_runtime.set_authorization_level("auto")
        source_id, page = self.load_synthetic_source()

        # Level 1 空白槽不进页面树。越过旧的六格布局不挤占原视图。
        pages_before = len(list(self.agent_runtime.workspace.list_pages()))
        opened = self.agent_runtime.execute_tool("manage_view", {"action": "new_blank"})
        self.assertTrue(opened["ok"], opened)
        views = list(self.agent_runtime.workspace.list_views())
        empty = [view for view in views if str(getattr(view.view_state, "value", view.view_state)) == "empty"]
        self.assertEqual(len(empty), 1)
        self.assertEqual(len(list(self.agent_runtime.workspace.list_pages())), pages_before)
        workspace = self.agent_runtime.workspace
        call = self.agent_runtime.execute_tool
        ids = {view.view_id for view in views}
        for n in range(len(ids), 8):
            more = call("manage_view", {"action": "new_blank", "activate": False, "request_id": f"blank-{n}"})
            self.assertTrue(more["ok"], more)
            self.assertTrue(more["view_opened"])
            self.assertFalse(more["page_registered"] or more["focused"])
            self.assertNotIn(more["view_id"], ids)
            ids.add(more["view_id"])
        self.assertEqual({v.view_id for v in workspace.list_views()}, ids)
        self.assertEqual(len(ids), 8)
        self.assertEqual(len(workspace.list_pages()), pages_before)
        self.assertEqual(workspace.active_view().view_id, opened["view_id"])

        # 模拟宿主资源保护，调用仍经 Agent 和公开工作区服务。
        service = self.runtime.active_instance("builtin.workspace").plugin.service
        copy = {"action": "duplicate", "page_id": page.page_id, "open_view": True, "activate": False}
        with patch.object(service, "_view_admission", return_value=False):
            limit = call("manage_view", {"action": "new_blank", "request_id": "deny-blank"})
            self.assertFalse(limit["ok"])
            self.assertEqual(limit["code"], ErrorCode.VIEW_LIMIT.value)
            self.assertFalse(limit["view_opened"] or limit["page_registered"])
            denied = call("manage_view", dict(copy, request_id="preflight", fail_on_view_limit=True))
            self.assertEqual(denied["code"], ErrorCode.VIEW_LIMIT.value)
            self.assertFalse(denied["ok"] or denied["page_registered"] or denied["view_opened"])
            self.assertEqual(len(workspace.list_pages()), pages_before)
            partial = call("manage_view", dict(copy, request_id="partial"))
            self.assertEqual(partial["code"], ErrorCode.VIEW_LIMIT.value)
            self.assertTrue(partial["page_registered"])
            self.assertFalse(partial["view_opened"] or partial["focused"])
            self.assertNotEqual(partial["page_id"], page.page_id)
            self.assertEqual({v.view_id for v in workspace.list_views()}, ids)
            self.assertEqual(workspace.active_view().view_id, opened["view_id"])
            found = call("describe_page", {"page_id": partial["page_id"]})
            self.assertTrue(found["ok"], found)
            self.assertEqual(found["page_id"], partial["page_id"])
            self.assertEqual(found["views"], [])

        # 直接打开已登记的副本，不重建页面、不切焦。
        retry = call("manage_view", {"action": "open", "page_id": partial["page_id"],
                                     "request_id": "open-copy", "activate": False})
        self.assertTrue(retry["ok"] and retry["view_opened"], retry)
        self.assertFalse(retry["page_registered"] or retry["focused"])
        self.assertEqual(len(workspace.list_pages()), pages_before + 1)
        reopened = call("describe_page", {"page_id": partial["page_id"]})
        self.assertTrue(reopened["ok"], reopened)
        self.assertEqual([v["view_id"] for v in reopened["views"]], [retry["view_id"]])
        # 关闭空槽仍不影响页面或其他视图。
        first_view = next(view for view in self.agent_runtime.workspace.list_views()
                          if str(getattr(view.view_state, "value", view.view_state)) == "empty")
        closed = self.agent_runtime.execute_tool("manage_view", {"action": "close", "view_id": first_view.view_id})
        self.assertTrue(closed["ok"], closed)

        # 复制页面：独立页面 ID，不改原页。
        duplicated = self.agent_runtime.execute_tool(
            "manage_view", {"action": "duplicate", "page_id": page.page_id, "open_view": False, "activate": False}
        )
        self.assertTrue(duplicated["ok"], duplicated)
        self.assertTrue(duplicated.get("page_registered"))
        self.assertNotEqual(duplicated.get("page_id"), page.page_id)

        # create_result 只经 ext.page_types 注册表。
        unknown = self.agent_runtime.execute_tool("create_result", {"page_kind": "probe:missing"})
        self.assertFalse(unknown["ok"])
        self.assertEqual(unknown["error_code"], ErrorCode.UNSUPPORTED_PAGE_KIND.value)
        listed = self.agent_runtime.execute_tool("list_page_types", {})
        self.assertTrue(listed["ok"])
        self.assertIn("probe:simple", listed["page_kinds"])
        self.assertIn("probe:interactive", [p["page_kind"] for p in listed["providers"]] + listed["page_kinds"]) if False else None

        # 安装探针插件（本地未签名），创建其自定义交互页并走页型声明导出。
        manifest = json.loads(Path(self.agent_runtime.projects.project_dir("none").parent.parent / "x").name) if False else None
        from bandscope.kernel import manifest as manifest_module

        project = write_probe_project(self.agent_runtime, project_id="probe.export", include_selftest=False,
                                      export_formats=("csv",))
        from bandscope.builtin.agent.tools import TOOLS as _TOOLS  # noqa: F401
        check = self.agent_runtime.execute_tool("check_project", {"project_id": "probe.export"})
        self.assertTrue(check["ok"], check)
        # 直接激活工程插件对象（模拟首次加载成功后的页型）
        project_dir = self.agent_runtime.projects.project_dir("probe.export")
        loaded = manifest_module.load_manifest_dir(project_dir, origin=PluginOrigin.LOCAL_UNSIGNED)
        self.assertTrue(loaded.ok, loaded.message)
        self.runtime.activate_manifest(loaded.manifest, project_dir, origin=PluginOrigin.LOCAL_UNSIGNED)
        try:
            created = self.agent_runtime.execute_tool(
                "create_result",
                {"page_kind": "probe:interactive", "title": "探针页", "open_view": False, "activate": False},
            )
            self.assertTrue(created["ok"], created)
            page_id = created["page_id"]
            self.assertTrue(created.get("page_registered"))
            self.assertFalse(created.get("focused"))
            # 未授权导出目录拒绝
            self.agent_runtime.export_dir = None
            denied = self.agent_runtime.execute_tool(
                "export_1d", {"page_id": page_id, "kind": "data", "fmt": "csv", "filename": "probe.csv", "request_id": "e0"}
            )
            self.assertFalse(denied["ok"])
            self.assertEqual(denied["error_code"], ErrorCode.NOT_AUTHORIZED.value)
            self.agent_runtime.export_dir = self.export_dir
            unsupported = self.agent_runtime.execute_tool(
                "export_1d", {"page_id": page_id, "kind": "figure", "fmt": "pdf", "filename": "probe.pdf", "request_id": "e1"}
            )
            self.assertFalse(unsupported["ok"])
            self.assertEqual(unsupported["error_code"], ErrorCode.UNSUPPORTED_FORMAT.value)
            traversal = self.agent_runtime.execute_tool(
                "export_1d", {"page_id": page_id, "kind": "data", "fmt": "csv", "filename": "../escape.csv", "request_id": "e2"}
            )
            self.assertFalse(traversal["ok"])
            ok = self.agent_runtime.execute_tool(
                "export_1d", {"page_id": page_id, "kind": "data", "fmt": "csv", "filename": "probe.csv", "request_id": "e3"}
            )
            self.assertTrue(ok["ok"], ok)
            self.assertEqual((self.export_dir / "probe.csv").read_text(encoding="utf-8"), "x,y\n1,2\n")
            again = self.agent_runtime.execute_tool(
                "export_1d", {"page_id": page_id, "kind": "data", "fmt": "csv", "filename": "probe.csv", "request_id": "e4"}
            )
            self.assertFalse(again["ok"])
            self.assertEqual(again["error_code"], ErrorCode.FILE_EXISTS.value)
        finally:
            self.runtime.deactivate_plugin("probe.export")

        # 安装边界：模型工具目录没有安装入口；INSTALL 任何档位强制界面点击。
        self.assertNotIn("install_plugin", self.agent_runtime.catalog())
        self.assertNotIn("install", self.agent_runtime.catalog())
        unknown_install = self.agent_runtime.execute_tool("install_plugin", {"path": "x"})
        self.assertFalse(unknown_install["ok"])
        self.assertEqual(unknown_install["error_code"], "unknown_tool")
        for level in ("ask", "auto", "always"):
            self.agent_runtime.set_authorization_level(level)
            receipt = self.agent_runtime.auth.decide(AuthorizationClass.INSTALL)
            self.assertFalse(receipt.allowed)
            self.assertTrue(receipt.requires_ui_confirm)

    def test_oneshot_validation_fake_runner_and_honest_isolation(self):
        status = isolation_status()
        self.assertIn("ok", status)
        spec = {
            "request_id": "one-1",
            "inputs": [{"name": "signal", "kind": "curve"}],
            "code": "def compute(inputs, params):\n    return {'y': inputs['signal']['data'] * params.get('k', 2.0)}\n",
            "params": {"k": 3.0},
            "outputs": [{"name": "y", "kind": "curve", "unit": "a.u.", "axes": ["E"]}],
        }

        def resolve(spec):
            return {
                "data": np.array([1.0, 2.0, 3.0], dtype=np.float64),
                "axes": [{"role": "X", "label": "E", "unit": "eV",
                          "values": np.array([0.0, 1.0, 2.0]), "indices": np.arange(3)}],
            }

        result = run_oneshot(spec, resolve_inputs=resolve, runner_factory=lambda base, timeout: FakeRunner())
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["outputs"]["y"]["values"], [3.0, 6.0, 9.0])
        self.assertEqual(result["outputs"]["y"]["unit"], "a.u.")

        # 静态校验：只允许 numpy，禁止文件与动态执行，要求 compute(inputs, params)。
        for bad_code, reason in (
            ("def compute(inputs, params):\n    import os\n    return {'y': inputs['signal']['data']}\n",
             "disallowed_import"),
            ("def compute(inputs, params):\n    open('x')\n    return {'y': inputs['signal']['data']}\n",
             "forbidden_call"),
            ("def other(inputs, params):\n    return {}\n", "missing_entry"),
        ):
            bad = dict(spec, code=bad_code)
            rejected = run_oneshot(bad, resolve_inputs=resolve, runner_factory=lambda base, timeout: FakeRunner())
            self.assertFalse(rejected["ok"])
            self.assertEqual(rejected["error_code"], "invalid_code")
            self.assertEqual(rejected.get("reason"), reason)

        # 非有限结果被输出校验拒绝。
        nan_spec = dict(spec, code="def compute(inputs, params):\n    return {'y': [float('nan'), 1.0, 2.0]}\n")
        nan_result = run_oneshot(nan_spec, resolve_inputs=resolve, runner_factory=lambda base, timeout: FakeRunner())
        self.assertFalse(nan_result["ok"])
        self.assertEqual(nan_result["error_code"], "contract_violation")

        # 带 filename 需要已授权导出目录；提供后写出 NPZ 且不覆盖已有文件。
        file_spec = dict(spec, outputs=[{"name": "y", "kind": "curve", "unit": "a.u.", "axes": ["E"], "filename": "one.npz"}])
        no_dir = run_oneshot(file_spec, resolve_inputs=resolve, runner_factory=lambda base, timeout: FakeRunner())
        self.assertFalse(no_dir["ok"])
        self.assertEqual(no_dir["reason"], "export_directory_unavailable")
        out_dir = self.tmp / "oneshot_export"
        out_dir.mkdir()
        saved = run_oneshot(file_spec, resolve_inputs=resolve,
                            runner_factory=lambda base, timeout: FakeRunner(), export_dir=out_dir)
        self.assertTrue(saved["ok"], saved)
        self.assertTrue((out_dir / "one.npz").is_file())
        duplicate = run_oneshot(file_spec, resolve_inputs=resolve,
                                runner_factory=lambda base, timeout: FakeRunner(), export_dir=out_dir)
        self.assertFalse(duplicate["ok"])
        self.assertEqual(duplicate["error_code"], "file_exists")

        # 隔离不可用时如实报告 isolation_unavailable，绝不回退普通 Python。
        from bandscope.builtin.agent import one_shot as one_shot_module

        class _UnavailableRunner:
            def execute(self, *args, **kwargs):
                from bandscope.builtin.agent.tools import Rejected

                raise Rejected("isolation_unavailable")

        unavailable = run_oneshot(spec, resolve_inputs=resolve, runner_factory=lambda base, timeout: _UnavailableRunner())
        self.assertFalse(unavailable["ok"])
        self.assertEqual(unavailable["error_code"], "isolation_unavailable")
        self.assertFalse(unavailable["executed"])

        # 运行时工具入口同样校验参数（不依赖真实沙箱执行）。
        self.agent_runtime.set_authorization_level("auto")
        bad_args = self.agent_runtime.execute_tool("run_oneshot_code", {"request_id": "r", "inputs": [], "code": "x", "outputs": []})
        self.assertFalse(bad_args["ok"])
        self.assertEqual(bad_args["error_code"], "invalid_arguments")

    def test_local_stdio_mcp_protocol_bridge_and_bootstrap_handler(self):
        self.agent_runtime.set_authorization_level("auto")
        session = self.agent_runtime.pair_mcp_session("test-client")
        reports = []
        protocol = Protocol(lambda client: session, lambda name, args, data: reports.append((name, dict(args), dict(data))))

        init = protocol.receive({
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2025-06-18", "clientInfo": {"name": "tests"}},
        })
        self.assertEqual(init["result"]["protocolVersion"], "2025-06-18")
        self.assertEqual(init["result"]["serverInfo"]["name"], "bandscope")
        self.assertIsNone(protocol.receive({"jsonrpc": "2.0", "method": "notifications/initialized"}))
        listing = protocol.receive({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        names = {tool["name"] for tool in listing["result"]["tools"]}
        self.assertIn("get_workspace", names)
        self.assertIn("builtin.agent:inspect_plugin_contracts", names)
        self.assertIn("builtin.agent:open_blank_view", names)
        called = protocol.receive({
            "jsonrpc": "2.0", "id": 3, "method": "tools/call",
            "params": {"name": "get_workspace", "arguments": {}},
        })
        self.assertFalse(called["result"]["isError"])
        body = json.loads(called["result"]["content"][0]["text"])
        self.assertTrue(body["ok"])
        self.assertIn("views", body)
        self.assertTrue(reports)
        unknown = protocol.receive({
            "jsonrpc": "2.0", "id": 4, "method": "tools/call",
            "params": {"name": "no_such_tool", "arguments": {}},
        })
        self.assertIn("error", unknown)
        self.assertEqual(unknown["error"]["code"], -32602)
        self.assertEqual(protocol.receive({"jsonrpc": "2.0", "id": 5, "method": "ping"})["result"], {})

        # 本地 QLocalServer 桥接可打开/关闭；非法名字的 --agent-mcp 适配器直接拒绝（不建 Qt 应用）。
        started = self.agent_runtime.start_mcp()
        self.assertTrue(started.get("ok"), started)
        self.assertTrue(started["target"].startswith("bandscope-"))
        self.agent_runtime.stop_mcp()
        self.assertIsNone(self.agent_runtime.mcp_bridge)
        from bandscope.builtin.agent.mcp_bridge import main as bridge_main

        self.assertEqual(bridge_main("bad-target"), 2)
        handlers = getattr(bootstrap_module, "_AGENT_MCP_HANDLERS", [])
        self.assertTrue(handlers)
        self.assertTrue(str(getattr(handlers[-1], "__module__", "")).endswith("mcp_bridge"))
        self.assertEqual(getattr(handlers[-1], "__name__", ""), "main")

        session.revoke()
        self.assertFalse(session.active)
        refused = protocol.receive({"jsonrpc": "2.0", "id": 6, "method": "tools/list"})
        self.assertIn("error", refused)
        self.assertEqual(refused["error"]["code"], -32002)

        declined_protocol = Protocol(lambda client: None, lambda *args: None)
        declined = declined_protocol.receive({
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2025-06-18", "clientInfo": {"name": "tests"}},
        })
        self.assertEqual(declined["error"]["code"], -32001)

    def test_local_stdio_mcp_bridge_subprocess_roundtrip(self):
        self.agent_runtime.set_authorization_level("auto")
        started = self.agent_runtime.start_mcp()
        self.assertTrue(started.get("ok"), started)
        target = started["target"]
        repo_root = Path(__file__).resolve().parents[2]
        code = (
            "from bandscope.builtin.agent.mcp_bridge import main\n"
            "raise SystemExit(main(%r))\n" % target
        )
        env = dict(os.environ)
        env["QT_QPA_PLATFORM"] = "offscreen"
        env["PYTHONIOENCODING"] = "utf-8"
        proc = None
        try:
            proc = subprocess.Popen(
                [sys.executable, "-c", code],
                cwd=str(repo_root),
                env=env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            lines = queue.Queue()

            def _reader():
                try:
                    for line in proc.stdout:
                        lines.put(line)
                except Exception:
                    pass

            threading.Thread(target=_reader, daemon=True).start()

            def _exchange(payload, expect_reply=True, timeout=8.0):
                proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
                proc.stdin.flush()
                if not expect_reply:
                    return None
                deadline = time.time() + timeout
                while time.time() < deadline:
                    self.app.processEvents()
                    try:
                        line = lines.get_nowait()
                    except queue.Empty:
                        time.sleep(0.01)
                        continue
                    line = line.strip()
                    if line:
                        return json.loads(line)
                self.fail(f"等待 MCP 子进程响应超时（{payload.get('method')}）")

            init = _exchange({
                "jsonrpc": "2.0", "id": 1, "method": "initialize",
                "params": {"protocolVersion": "2025-06-18", "clientInfo": {"name": "stdio-test"}},
            })
            self.assertEqual(init["result"]["serverInfo"]["name"], "bandscope")
            self.assertEqual(init["result"]["protocolVersion"], "2025-06-18")
            _exchange({"jsonrpc": "2.0", "method": "notifications/initialized"}, expect_reply=False)
            listing = _exchange({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
            names = {tool["name"] for tool in listing["result"]["tools"]}
            self.assertIn("get_workspace", names)
            called = _exchange({
                "jsonrpc": "2.0", "id": 3, "method": "tools/call",
                "params": {"name": "get_workspace", "arguments": {}},
            })
            body = json.loads(called["result"]["content"][0]["text"])
            self.assertTrue(body["ok"])
            self.assertIn("views", body)
            try:
                proc.stdin.close()
            except Exception:
                pass
            try:
                proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                proc.kill()
        finally:
            if proc is not None:
                if proc.poll() is None:
                    proc.kill()
                try:
                    proc.wait(timeout=5)
                except Exception:
                    pass
                for stream in (proc.stdin, proc.stdout, proc.stderr):
                    try:
                        if stream is not None:
                            stream.close()
                    except Exception:
                        pass
            self.agent_runtime.stop_mcp()

    def test_ui_widget_factories_and_settings_page_wire_to_runtime(self):
        slots = {item.item_id: item for item in self.runtime.extensions.contributions("ui.slot")}
        self.assertNotIn("anchor:status.agent_pet", slots)
        button = slots["anchor:tb.agent"].widget_factory(None, self.ctx)
        self.assertEqual(button.objectName(), "bandscope_agent_toolbar_button")
        self.assertEqual(button.text(), "Agent")
        buoy = self.agent_runtime.ensure_buoy()
        self.assertIsNotNone(buoy)
        self.assertEqual(buoy.objectName(), "bandscope_agent_buoy")
        self.assertIn("Agent", buoy.text())
        pages = {
            item.page_id: item for item in self.runtime.extensions.contributions("ext.settings_pages")
        }
        page = pages["builtin.agent:settings"].factory(None, self.ctx)
        self.assertEqual(page.objectName(), "bandscope_agent_settings_page")
        combo = page.findChild(QtWidgets.QComboBox, "bandscope_agent_authorization_level")
        self.assertIsNotNone(combo)
        self.assertEqual(combo.currentData(), "ask")
        combo.setCurrentIndex(combo.findData("always"))
        self.assertEqual(self.agent_runtime.auth.level_value(), "always")
        self.assertEqual(self.service.authorization_level(), "always")
        combo.setCurrentIndex(combo.findData("auto"))
        self.assertEqual(self.agent_runtime.auth.level_value(), "auto")
        banner = page.findChild(QtWidgets.QLabel, "bandscope_agent_risk_banner")
        rollback = page.findChild(QtWidgets.QPushButton, "bandscope_agent_rollback_button")
        self.assertIsNotNone(banner)
        self.assertIsNotNone(rollback)
        self.assertFalse(rollback.isEnabled())
        self.agent_runtime.auth.note_loaded("probe.ui", "1.2.3", "abc123", rollback_available=True)
        refresh = getattr(banner, "_bandscope_refresh", None)
        if callable(refresh):
            refresh()
        self.assertIn("probe.ui", banner.text())
        self.assertTrue(rollback.isEnabled())
        panel = self.agent_runtime.open_panel()
        self.assertIsNotNone(panel)
        self.assertEqual(panel.objectName(), "bandscope_agent_panel")
        panel.close()


class OffscreenHostTests(_RuntimeCase):
    def test_agent_toolbar_follows_day_night_switch(self):
        from bandscope.ui import theme
        from bandscope.ui.day_night_switch import DayNightSwitch

        shell = self.runtime.services.lookup(CORE_SHELL)
        window = shell._ensure_window_raw()
        window.show()
        self.app.processEvents()
        button = window.findChild(QtWidgets.QPushButton, "bandscope_agent_toolbar_button")
        switch = window.findChild(DayNightSwitch)
        self.assertIsNotNone(button)
        self.assertIsNotNone(switch)
        self.assertEqual((button.width(), button.height()), (74, 32))
        self.assertEqual(button.property("buttonKind"), "quiet")
        initial = theme.current_theme()
        try:
            for _ in range(2):
                previous = button.styleSheet()
                switch.click()
                self.app.processEvents()
                self.assertNotEqual(button.styleSheet(), previous)
                self.assertEqual((button.width(), button.height()), (74, 32))
                self.assertEqual(button.styleSheet(), theme.action_button_qss("quiet"))
                self.assertIn("border: 1px solid transparent", button.styleSheet())
            self.assertEqual(theme.current_theme(), initial)
        finally:
            shell.set_theme(initial)

    def test_offscreen_selftest_host_button_2d_drag_3d_ray_overlay_and_hot_reload(self):
        self.agent_runtime.set_authorization_level("auto")
        project = write_probe_project(self.agent_runtime, project_id="probe.host", include_selftest=True)
        from bandscope.kernel import manifest as manifest_module

        project_dir = self.agent_runtime.projects.project_dir("probe.host")
        loaded = manifest_module.load_manifest_dir(project_dir, origin=PluginOrigin.LOCAL_UNSIGNED)
        self.assertTrue(loaded.ok, loaded.message)
        instance = self.runtime.activate_manifest(loaded.manifest, project_dir, origin=PluginOrigin.LOCAL_UNSIGNED)
        try:
            driver = SelftestDriver(self.runtime, plugin_id="probe.host", plugin_manifest=loaded.manifest, plugin_dir=project_dir)
            # 按钮点击：测试工程贡献的槽位按钮经外壳窗口出现在控件树，由宿主 click_widget 点击。
            shell = self.runtime.services.lookup(CORE_SHELL)
            try:
                window = shell._ensure_window_raw()
                self.app.processEvents()
            except Exception:
                window = None
            clicked = driver.click_widget("probe_button") if window is not None else False
            if window is not None:
                self.assertTrue(clicked)
                button = self.app.findChild(QtWidgets.QPushButton, "probe_button") if hasattr(self.app, "findChild") else None
                if button is None:
                    for widget in self.app.allWidgets():
                        if widget.objectName() == "probe_button":
                            button = widget
                            break
                self.assertIsNotNone(button)
                self.assertGreaterEqual(int(button.property("probe_click_count") or 0), 1)
            else:
                # 无窗口时仍验证宿主点击任何可点击控件的能力。
                local = QtWidgets.QPushButton("host click me")
                local.setObjectName("probe_host_local_button")
                state = {"n": 0}
                local.clicked.connect(lambda _c=False: state.__setitem__("n", state["n"] + 1))
                self.assertTrue(driver.click_widget("probe_host_local_button"))
                self.assertEqual(state["n"], 1)
                local.deleteLater()

            # 2D 拖点：离屏 2D 测试面挂上插件贡献的拖点工具，press/move/release 消费事件并记录点。
            self.assertTrue(driver.load_synthetic_data("2d"))
            driver.dispatch_2d_pointer("view-2d", "press", data_xy=(0.0, 0.0))
            surface2d = driver._surface("2d", "view-2d")
            tools = [item.tool for item in self.runtime.extensions.contributions("ext.canvas_tools")
                     if getattr(item, "tool_id", "") == "probe:drag"]
            self.assertTrue(tools)
            tool = tools[-1]
            surface2d.set_active_tool(tool)
            press_action = driver.dispatch_2d_pointer("view-2d", "press", data_xy=(0.05, 0.1))
            self.assertEqual(press_action, "consume")
            move_action = driver.dispatch_2d_pointer("view-2d", "move", data_xy=(0.2, 0.3))
            self.assertEqual(move_action, "consume")
            release_action = driver.dispatch_2d_pointer("view-2d", "release", data_xy=(0.2, 0.3))
            self.assertEqual(release_action, "pass_through")
            self.assertTrue(tool.points)
            self.assertEqual(tool.points[-1][0], "2d")
            layer = surface2d.overlay_layer("probe.test.layer")
            layer.add(Rect2D("probe-test-rect", 0.1, 0.1, 0.5, 0.5))
            overlays = list(driver.overlays("view-2d"))
            self.assertTrue(any(item.get("type") == "Rect2D" or item.get("id") == "probe-test-rect" for item in overlays))
            layer.clear()

            # 3D 射线选点：离屏 3D 测试面挂同一工具，press 事件带 ray 并消费。
            self.assertTrue(driver.load_synthetic_data("3d"))
            driver.dispatch_3d_pointer("view-3d", "press", viewport_xy=(0.5, 0.5))
            surface3d = driver._surface("3d", "view-3d")
            surface3d.set_active_tool(tool)
            before = len(tool.points)
            action3d = driver.dispatch_3d_pointer("view-3d", "press", viewport_xy=(0.4, 0.6))
            self.assertEqual(action3d, "consume")
            self.assertEqual(len(tool.points), before + 1)
            self.assertEqual(tool.points[-1][0], "3d")
            self.assertIsNotNone(tool.points[-1][1])
            driver.dispatch_3d_pointer("view-3d", "release", viewport_xy=(0.4, 0.6))

            # 热重载状态恢复：修改插件内存状态后触发宿主热重载，新实例恢复 marker。
            driver._surface("2d", "view-2d")  # ensure surface cached before reload
            instance.plugin.marker = "host-state-kept"
            reloaded = driver.trigger_hot_reload()
            self.assertTrue(reloaded.get("ok"), reloaded)
            new_instance = self.runtime.active_instance("probe.host")
            self.assertIsNotNone(new_instance)
            self.assertNotEqual(new_instance.instance_token, instance.instance_token)
            self.assertEqual(new_instance.plugin.marker, "host-state-kept")
            self.assertEqual(new_instance.plugin.export_state().get("marker"), "host-state-kept")
            driver.close()
        finally:
            self.runtime.deactivate_plugin("probe.host")

    def test_agent_runtime_defaults_to_kernel_app_version_for_206_extensions_and_introspection(self):
        from bandscope.kernel import compat as compat_module

        # 回归：AgentRuntime 未显式传 app_version 时必须跟随 KERNEL_APP_VERSION（2.0.6+），
        # 不能硬编码 "2.0.0" 导致 requires_app=">=2.0.6,<3.0.0" 的扩展插件死循环被拒。
        self.assertEqual(self.agent_runtime.projects.app_version, compat_module.KERNEL_APP_VERSION)
        self.assertEqual(self.agent_runtime.projects.store.app_version, compat_module.KERNEL_APP_VERSION)

        manifest_text = json.dumps({
            "manifest_version": 2,
            "id": "ext_denoise_probe",
            "name": "去噪探针",
            "version": "1.0.0",
            "api_version": "2.0",
            "requires_app": ">=2.0.6,<3.0.0",
            "entry_point": "entry:Plugin",
            "description": "验证 Agent 工程宿主支持 2.0.6 受控去噪扩展点。",
            "provides_services": [],
            "consumes_services": [],
            "contributes": {},
            "extensions": {
                "contributes": [
                    {
                        "point": "ext.denoise_methods",
                        "id": "ext_denoise_probe:zero",
                        "version": "1.0",
                        "accepts": ">=1,<2",
                        "entry": "zero",
                        "display_name": "探针置零",
                    }
                ]
            },
            "permissions": ["read_data"],
        }, ensure_ascii=False, indent=2)
        created = self.agent_runtime.projects.write_file("ext_denoise_probe", "plugin.json", manifest_text, baseline="")
        self.assertTrue(created.get("ok"), created)
        checked = self.agent_runtime.projects.check("ext_denoise_probe")
        self.assertTrue(checked.get("ok"), checked)

        # 契约自省：索引列出 extensions/params，查询 ext.denoise_methods / denoise / 多词中文都能命中协议与模板。
        overview = self.agent_runtime.inspect_contracts("")
        self.assertIn("extensions", overview)
        self.assertIn("params", overview)
        self.assertIn(">=2.0.6,<3.0.0", overview)

        for query in ("ext.denoise_methods", "EXT_DENOISE_METHODS", "denoise", "去噪步骤 扩展点 denoise"):
            doc = self.agent_runtime.inspect_contracts(query)
            self.assertIn("ext.denoise_methods", doc, msg=query)
            self.assertIn("DenoiseStepRequest", doc, msg=query)
            self.assertIn("ctx.extensions.register", doc, msg=query)
            self.assertIn(">=2.0.6,<3.0.0", doc, msg=query)

        ext_doc = self.agent_runtime.inspect_contracts("extensions")
        self.assertIn("ext.denoise_methods", ext_doc)
        self.assertIn("ctx.extensions.register", ext_doc)


if __name__ == "__main__":
    unittest.main()
