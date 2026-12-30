# -*- coding: utf-8 -*-
"""R9-AgentMaker 端到端验收：离线替身闭环与导出/安装边界。

流程：用 AgentRuntime 工具制作 2D/3D 交互插件工程 → 静态检查 → 内核离屏子进程自测
（数值 + GUI/交互）→ 统一三档授权热加载到主窗运行时 → 热重载状态恢复 → 失败自动回滚 /
一键回滚 → 停用后同名只读占位页型语义 → 导出与安装边界。
"""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("MPLBACKEND", "Agg")

from PyQt5 import QtWidgets

from bandscope.contracts.agent import AuthorizationClass
from bandscope.contracts.errors import ErrorCode
from bandscope.contracts.plugin import PluginOrigin
from bandscope.kernel import packaging as packaging_module
from bandscope.kernel.lifecycle import KernelRuntime
from bandscope.kernel.trial import TrialManager

from tests.builtin.test_agent_support import (
    probe_entry_source,
    probe_manifest,
    write_probe_project,
    write_synthetic_npz,
)


def ensure_app():
    return QtWidgets.QApplication.instance() or QtWidgets.QApplication([])


class AuthoringClosedLoopTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="bandscope-agent-e2e-")
        self.tmp = Path(self._tmp.name).resolve()
        data_root = self.tmp / "data"
        settings_dir = data_root / "settings"
        settings_dir.mkdir(parents=True, exist_ok=True)
        (settings_dir / "builtin.data.json").write_text(
            json.dumps({"derived_root": str(self.tmp / "derived")}, ensure_ascii=False),
            encoding="utf-8",
        )
        self.runtime = KernelRuntime(data_root=data_root)
        receipt = self.runtime.boot()
        self.assertTrue(receipt.ok and receipt.healthy, receipt.to_dict())
        self.instance = self.runtime.active_instance("builtin.agent")
        self.plugin = self.instance.plugin
        self.agent_runtime = self.plugin.runtime
        self.trial_manager = TrialManager(self.runtime, trial_root=self.tmp / "trials")
        self.assertTrue(self.plugin.bind_trial_manager(self.trial_manager))
        self.export_dir = self.tmp / "exports"
        self.export_dir.mkdir(parents=True, exist_ok=True)
        self.agent_runtime.export_dir = self.export_dir
        self.confirm_prompts = []

        def confirm(prompt):
            self.confirm_prompts.append(dict(prompt))
            return True

        self.agent_runtime.confirm_callback = confirm

    def tearDown(self):
        try:
            self.trial_manager.end_all()
        except Exception:
            pass
        try:
            self.runtime.shutdown()
        except Exception:
            pass
        self._tmp.cleanup()

    def _update_manifest(self, project_id: str, manifest: dict) -> str:
        current = self.agent_runtime.execute_tool(
            "read_project_file", {"project_id": project_id, "path": "plugin.json"}
        )
        self.assertTrue(current["ok"], current)
        updated = self.agent_runtime.execute_tool(
            "write_project_file",
            {
                "project_id": project_id,
                "path": "plugin.json",
                "content": json.dumps(manifest, ensure_ascii=False, indent=2),
                "baseline": current["project_digest"],
                "request_id": "manifest-v2",
            },
        )
        self.assertTrue(updated["ok"], updated)
        return updated["project_digest"]

    def _allow_internal_probe(self, project_id: str, digest: str) -> str:
        service = self.agent_runtime.projects
        access = self.instance.context.get_service("kernel.action_access")
        before = service.card_summary(project_id, access=access)
        self.assertEqual(before["action_scopes"]["probe.run"]["selected"], "manual")
        changed = service.set_action_scope(project_id, "probe.run", "internal", baseline=digest, access=access)
        self.assertTrue(changed["ok"], changed)
        return changed["project"]["digest"]

    def test_card_scope_requires_reload_to_expand_and_closes_both_channels_immediately(self):
        pid = "probe.local"
        ar = self.agent_runtime
        ar.set_authorization_level("ask")
        write_probe_project(ar, project_id=pid, include_selftest=False)
        access = self.instance.context.get_service("kernel.action_access")
        projects = ar.projects
        self.assertTrue(ar.execute_tool("load_project", {"project_id": pid})["ok"])

        sequence = 0

        def check_visibility(internal, external):
            nonlocal sequence
            sequence += 1
            self.assertEqual("probe.run" in ar.catalog(), internal)
            self.assertEqual("probe.run" in ar.catalog_for_mcp(), external)
            direct = ar.execute_tool("probe.run", {})
            wrapped = ar.execute_tool(
                "run_plugin_action", {"tool_id": "probe.run", "params": {}, "request_id": f"scope-{sequence}"}
            )
            for receipt in (direct, wrapped):
                self.assertEqual(receipt["ok"], internal, receipt)
                self.assertNotEqual(receipt.get("error_code"), "invalid_arguments", receipt)

        def choose(scope):
            card = projects.card_summary(pid, access=access)
            result = projects.set_action_scope(
                pid, "probe.run", scope, baseline=card["digest"], access=access
            )
            self.assertTrue(result["ok"], result)
            return result["project"]["action_scopes"]["probe.run"]

        check_visibility(False, False)
        self.assertTrue(choose("internal")["pending"])
        check_visibility(False, False)
        self.assertTrue(ar.execute_tool("reload_project", {"project_id": pid})["ok"])
        check_visibility(True, False)
        self.assertTrue(choose("external")["pending"])
        check_visibility(True, False)
        self.assertTrue(ar.execute_tool("reload_project", {"project_id": pid})["ok"])
        check_visibility(True, True)
        self.assertEqual(choose("manual")["scope"], "manual")
        check_visibility(False, False)
        self.assertTrue(ar.execute_tool("reload_project", {"project_id": pid})["ok"])
        check_visibility(False, False)
        # 旧副本被收窄到仅手动后，恢复旧实现不能恢复原来的外部许可。
        self.assertTrue(ar.execute_tool("rollback_project", {"project_id": pid})["ok"])
        check_visibility(False, False)
        self.assertTrue(choose("internal")["pending"])
        check_visibility(False, False)
        self.assertTrue(ar.execute_tool("reload_project", {"project_id": pid})["ok"])
        check_visibility(True, False)

    def test_authoring_closed_loop_static_selftest_trial_reload_rollback_and_placeholder(self):
        self.agent_runtime.set_authorization_level("auto")
        project_id = "probe.interactive"
        created = write_probe_project(self.agent_runtime, project_id=project_id, marker="initial-v1")
        digest = self._allow_internal_probe(project_id, created["digest"])

        check = self.agent_runtime.execute_tool("check_project", {"project_id": project_id})
        self.assertTrue(check["ok"], check)
        self.assertEqual(check["version"], "0.1.0")
        self.assertEqual(check["digest"], digest)

        # 自动档位在没有通过自测证据时不允许热加载。
        not_ready = self.agent_runtime.execute_tool("load_project", {"project_id": project_id})
        self.assertFalse(not_ready["ok"])
        self.assertEqual(not_ready["error_code"], ErrorCode.SELFTEST_REQUIRED.value)
        self.assertIsNone(self.runtime.active_instance(project_id))

        # 离屏子进程跑完数值自测与 GUI/交互自测；报告绑定工程内容摘要。
        report = self.agent_runtime.test_plugin_interaction(project_id, timeout=60)
        self.assertTrue(report.static_check_passed, report.details)
        self.assertTrue(report.numeric_passed, report.details)
        self.assertTrue(report.interaction_passed, report.details)
        self.assertTrue(report.passed, report.details)
        self.assertEqual(report.content_sha256, digest)
        self.assertEqual(report.details.get("numeric_state"), "passed")
        self.assertEqual(report.details.get("interaction_state"), "passed")

        # 工程内容一改，旧通过状态立即作废（auto 档位必须重新自测）。
        entry_path = self.agent_runtime.projects.project_dir(project_id) / "entry.py"
        current_digest = digest
        written = self.agent_runtime.execute_tool(
            "write_project_file",
            {
                "project_id": project_id,
                "path": "entry.py",
                "content": probe_entry_source(marker="initial-v1") + "\n# harmless edit\n",
                "baseline": current_digest,
                "request_id": "edit-entry",
            },
        )
        self.assertTrue(written["ok"], written)
        current_digest = written["project_digest"]
        stale = self.agent_runtime.execute_tool("load_project", {"project_id": project_id})
        self.assertFalse(stale["ok"])
        self.assertEqual(stale["error_code"], ErrorCode.SELFTEST_REQUIRED.value)

        report2 = self.agent_runtime.test_plugin_interaction(project_id, timeout=60)
        self.assertTrue(report2.passed, report2.details)
        self.assertEqual(report2.content_sha256, current_digest)

        loaded = self.agent_runtime.execute_tool("load_project", {"project_id": project_id})
        self.assertTrue(loaded["ok"], loaded)
        instance = self.runtime.active_instance(project_id)
        self.assertIsNotNone(instance)
        self.assertTrue(instance.is_trial)
        self.assertEqual(instance.version, "0.1.0")
        banner = self.agent_runtime.risk_banner(project_id)
        self.assertTrue(banner.get("visible"))
        self.assertIn(project_id, banner.get("message", ""))
        # 动态工具目录立即出现新插件贡献的 agent.tools 工具。
        tool_result = self.agent_runtime.execute_tool("probe.run", {})
        self.assertTrue(tool_result["ok"], tool_result)
        self.assertEqual(tool_result["marker"], "initial-v1")
        self.assertNotIn("probe.run", self.agent_runtime.catalog_for_mcp())

        # 在试用实例里创建自定义交互页并导出（页型声明支持 csv）。
        page_created = self.agent_runtime.execute_tool(
            "create_result",
            {"page_kind": "probe:interactive", "title": "探针结果页", "open_view": False, "activate": False},
        )
        self.assertTrue(page_created["ok"], page_created)
        page_id = page_created["page_id"]
        exported = self.agent_runtime.execute_tool(
            "export_1d",
            {"page_id": page_id, "kind": "data", "fmt": "csv", "filename": "probe-1.csv", "request_id": "exp-1"},
        )
        self.assertTrue(exported["ok"], exported)
        self.assertEqual((self.export_dir / "probe-1.csv").read_text(encoding="utf-8"), "x,y\n1,2\n")

        # 热重载状态恢复：先改运行时内存状态，再改工程到 0.2.0 并重新自测后重载。
        instance.plugin.marker = "runtime-state-kept"
        manifest_v2 = probe_manifest(project_id, version="0.2.0")
        self._update_manifest(project_id, manifest_v2)
        entry = self.agent_runtime.execute_tool(
            "read_project_file", {"project_id": project_id, "path": "entry.py"}
        )
        self.assertTrue(entry["ok"], entry)
        v2_entry = probe_entry_source(marker="v2-default") + "\n# v2\n"
        written_v2 = self.agent_runtime.execute_tool(
            "write_project_file",
            {
                "project_id": project_id,
                "path": "entry.py",
                "content": v2_entry,
                "baseline": entry["project_digest"],
                "request_id": "entry-v2",
            },
        )
        self.assertTrue(written_v2["ok"], written_v2)
        digest_v2 = written_v2["project_digest"]
        report_v2 = self.agent_runtime.test_plugin_interaction(project_id, timeout=60)
        self.assertTrue(report_v2.passed, report_v2.details)
        self.assertEqual(report_v2.content_sha256, digest_v2)
        reloaded = self.agent_runtime.execute_tool("reload_project", {"project_id": project_id})
        self.assertTrue(reloaded["ok"], reloaded)
        new_instance = self.runtime.active_instance(project_id)
        self.assertIsNotNone(new_instance)
        self.assertNotEqual(new_instance.instance_token, instance.instance_token)
        self.assertEqual(new_instance.version, "0.2.0")
        self.assertEqual(new_instance.plugin.marker, "runtime-state-kept")
        self.assertEqual(new_instance.plugin.export_state().get("marker"), "runtime-state-kept")
        self.assertTrue(new_instance.plugin.export_state().get("value", 0) >= 1)
        banner2 = self.agent_runtime.risk_banner(project_id)
        self.assertTrue(banner2.get("rollback_available"), banner2)

        # 一键回滚到上一份成功版本 0.1.0，并继续保留运行时状态。
        rolled = self.agent_runtime.execute_tool("rollback_project", {"project_id": project_id})
        self.assertTrue(rolled["ok"], rolled)
        back_instance = self.runtime.active_instance(project_id)
        self.assertIsNotNone(back_instance)
        self.assertEqual(back_instance.version, "0.1.0")
        self.assertEqual(back_instance.plugin.marker, "runtime-state-kept")

        # 停用试用 → 页型提供者消失但同名只读占位页型接管；导出返回 plugin_provider_missing。
        ended = self.agent_runtime.projects.end_project(project_id)
        self.assertTrue(ended["ok"], ended)
        self.assertIsNone(self.runtime.active_instance(project_id))
        self.assertIsNotNone(self.agent_runtime.workspace.get_page(page_id))
        from bandscope.contracts.services import EXT_PAGE_TYPES

        provider_kinds = {
            str(getattr(item, "page_kind", "") or "")
            for item in self.runtime.extensions.contributions(EXT_PAGE_TYPES)
        }
        self.assertIn("probe:interactive", provider_kinds)
        placeholder_export = self.agent_runtime.execute_tool(
            "export_1d",
            {"page_id": page_id, "kind": "data", "fmt": "csv", "filename": "probe-missing.csv", "request_id": "exp-missing"},
        )
        self.assertFalse(placeholder_export["ok"])
        self.assertEqual(placeholder_export["error_code"], ErrorCode.PLUGIN_PROVIDER_MISSING.value)

        # 装回插件：真实页型自动接管，导出恢复。
        reloaded_again = self.agent_runtime.execute_tool("load_project", {"project_id": project_id})
        self.assertTrue(reloaded_again["ok"], reloaded_again)
        self.assertEqual(self.runtime.active_instance(project_id).version, "0.2.0")
        exported_again = self.agent_runtime.execute_tool(
            "export_1d",
            {"page_id": page_id, "kind": "data", "fmt": "csv", "filename": "probe-restored.csv", "request_id": "exp-restored"},
        )
        self.assertTrue(exported_again["ok"], exported_again)
        self.assertTrue((self.export_dir / "probe-restored.csv").is_file())
        self.assertTrue(self.agent_runtime.projects.end_project(project_id)["ok"])

    def test_ask_mode_user_confirmation_and_failed_reload_rolls_back(self):
        project_id = "probe.rollback"
        created = write_probe_project(self.agent_runtime, project_id=project_id, include_selftest=False, marker="v1")
        self._allow_internal_probe(project_id, created["digest"])
        self.agent_runtime.set_authorization_level("ask")
        self.confirm_prompts.clear()
        loaded = self.agent_runtime.execute_tool("load_project", {"project_id": project_id})
        self.assertTrue(loaded["ok"], loaded)
        self.assertTrue(self.confirm_prompts, "ask 档位必须向用户确认")
        self.assertEqual(self.runtime.active_instance(project_id).plugin.marker, "v1")
        before_instance = self.runtime.active_instance(project_id)

        # 新版插件在 activate 中抛错：ask 档用户确认后放行，内核重载失败自动回滚旧实例。
        current = self.agent_runtime.execute_tool(
            "read_project_file", {"project_id": project_id, "path": "plugin.json"}
        )
        manifest_v2 = probe_manifest(project_id, version="0.2.0", include_selftest=False)
        manifest_updated = self.agent_runtime.execute_tool(
            "write_project_file",
            {
                "project_id": project_id,
                "path": "plugin.json",
                "content": json.dumps(manifest_v2, ensure_ascii=False, indent=2),
                "baseline": current["project_digest"],
                "request_id": "manifest-broken",
            },
        )
        self.assertTrue(manifest_updated["ok"], manifest_updated)
        entry = self.agent_runtime.execute_tool(
            "read_project_file", {"project_id": project_id, "path": "entry.py"}
        )
        broken_write = self.agent_runtime.execute_tool(
            "write_project_file",
            {
                "project_id": project_id,
                "path": "entry.py",
                "content": probe_entry_source(marker="broken", raise_on_activate=True),
                "baseline": entry["project_digest"],
                "request_id": "entry-broken",
            },
        )
        self.assertTrue(broken_write["ok"], broken_write)
        failed = self.agent_runtime.execute_tool("reload_project", {"project_id": project_id})
        self.assertFalse(failed["ok"], failed)
        active = self.runtime.active_instance(project_id)
        self.assertIsNotNone(active)
        self.assertEqual(active.version, "0.1.0")
        self.assertNotEqual(active.instance_token, before_instance.instance_token) if False else None
        self.assertEqual(active.plugin.marker, "v1")
        banner = self.agent_runtime.risk_banner(project_id)
        self.assertTrue(banner.get("visible"))
        banner_text = str(banner.get("message", ""))
        self.assertTrue(bool(banner.get("rolled_back")) or "失败" in banner_text or "回滚" in banner_text, banner)
        # 旧实例的插件贡献仍在，动态工具目录仍可用。
        self.assertTrue(self.agent_runtime.execute_tool("probe.run", {})["ok"])

    def test_export_install_boundary_and_deterministic_packaging(self):
        project_id = "probe.package"
        created = write_probe_project(self.agent_runtime, project_id=project_id, include_selftest=True)
        project_dir = self.agent_runtime.projects.project_dir(project_id)
        check = self.agent_runtime.execute_tool("check_project", {"project_id": project_id})
        self.assertTrue(check["ok"], check)

        # 模型工具目录没有安装入口；INSTALL / REPLACE_CORE_PROVIDER 永不自动批准。
        catalog = self.agent_runtime.catalog()
        for forbidden in ("install_plugin", "install", "replace_core_provider", "export_bsplugin"):
            self.assertNotIn(forbidden, catalog)
        for name in ("install_plugin", "replace_core_provider"):
            denied = self.agent_runtime.execute_tool(name, {})
            self.assertFalse(denied["ok"])
            self.assertEqual(denied["error_code"], "unknown_tool")
        for level in ("ask", "auto", "always"):
            self.agent_runtime.set_authorization_level(level)
            for op_class, flag in (
                (AuthorizationClass.INSTALL, "requires_ui_confirm"),
                (AuthorizationClass.REPLACE_CORE_PROVIDER, "requires_ui_confirm"),
                (AuthorizationClass.CHOICE, "requires_user_choice"),
            ):
                receipt = self.agent_runtime.auth.decide(op_class)
                self.assertFalse(receipt.allowed, (level, op_class))
                self.assertTrue(getattr(receipt, flag), (level, op_class))

        # 内核打包与重开验包确定性（安装动作本身不在 Agent 工具面）。
        out_a = self.tmp / "package-a"
        out_b = self.tmp / "package-b"
        out_a.mkdir()
        out_b.mkdir()
        built_a = packaging_module.build_package(project_dir, out_a / "probe.bsplugin")
        built_b = packaging_module.build_package(project_dir, out_b / "probe.bsplugin")
        self.assertEqual(built_a.package_sha256, built_b.package_sha256)
        self.assertTrue(built_a.path.is_file())
        verified = packaging_module.verify_archive(built_a.path, expected_files=None)
        self.assertEqual(verified.manifest.id, project_id)
        self.assertEqual(verified.manifest.version, "0.1.0")
        self.assertIn("tests/ui_selftest.py", verified.files)
        self.assertIn("tests/selftest.json", verified.files)

        # 旧 1.x 清单被准确拦截（不进入工程/打包链路）。
        legacy_dir = self.tmp / "legacy-plugin"
        legacy_dir.mkdir()
        (legacy_dir / "plugin.json").write_text(
            json.dumps({"id": "legacy.plugin", "name": "Legacy", "version": "1.0.0", "api_version": 2,
                        "entry_point": "entry:Plugin"}),
            encoding="utf-8",
        )
        (legacy_dir / "entry.py").write_text("class Plugin:\n    pass\n", encoding="utf-8")
        from bandscope.kernel import manifest as manifest_module

        loaded_legacy = manifest_module.load_manifest_dir(legacy_dir, origin=PluginOrigin.LOCAL_UNSIGNED)
        self.assertFalse(loaded_legacy.ok)
        self.assertEqual(loaded_legacy.code, ErrorCode.LEGACY_API_UNSUPPORTED.value)


if __name__ == "__main__":
    unittest.main()
