# -*- coding: utf-8 -*-
"""阶段 5 验收：扩展工程模板、双工程隔离试用与离屏自测摘要联动失效、插件管理页扩展展示/影响预检/事件刷新。"""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("MPLBACKEND", "Agg")

from PyQt5.QtWidgets import QApplication

from bandscope.builtin.shell.plugin_manager import (
    InstalledPluginInfo,
    PluginAdminBackend,
    PluginManagerPage,
)
from bandscope.contracts.errors import ErrorCode
from bandscope.contracts.services import (
    EVENT_KERNEL_EXTENSIONS_CHANGED,
    EVENT_KERNEL_PLUGIN_RESUMED,
    EVENT_KERNEL_PLUGIN_SUSPENDED,
)
from bandscope.contracts.ui import CommandReceipt
from bandscope.kernel import compat as compat_module
from bandscope.kernel import lifecycle
from bandscope.kernel import projects as projects_module
from bandscope.kernel import selftest_runner
from bandscope.kernel.trial import TrialManager


class _FakeAdminBackend(PluginAdminBackend):
    def __init__(self) -> None:
        self.installed = [
            InstalledPluginInfo(plugin_id="lab_host", name="宿主扩展插件", version="1.0.0", enabled=True),
            InstalledPluginInfo(plugin_id="lab_dep", name="强依赖插件", version="1.0.0", enabled=True, status_text="已暂停"),
        ]
        self.toggles: List[Any] = []
        self.uninstalls: List[Any] = []
        self.impact_calls: List[Any] = []

    def list_installed(self):
        return tuple(self.installed)

    def preview_impact(self, plugin_id: str, *, action: str = "disable") -> Dict[str, Any]:
        self.impact_calls.append((plugin_id, action))
        return {
            "plugin_id": plugin_id,
            "action": action,
            "direct_dependents": ["lab_dep"],
            "indirect_dependents": [],
            "suspend_order": ["lab_dep"],
            "degraded_contributions": [{"contribution_id": "lab_opt:m1", "owner_plugin_id": "lab_opt"}],
            "running_tasks": ["task-1"],
            "requires_confirmation": True,
        }

    def extension_catalog_snapshot(self) -> Dict[str, Any]:
        return {
            "points": [{"point_id": "lab_host:models", "owner_plugin_id": "lab_host", "version": "1.0"}],
            "contributions": [
                {"point_id": "lab_host:models", "contribution_id": "lab_dep:line", "owner_plugin_id": "lab_dep", "available": False, "unavailable_reason": "依赖已暂停"}
            ],
        }

    def set_enabled(self, plugin_id: str, enabled: bool, *, confirmed: bool = False) -> CommandReceipt:
        self.toggles.append((plugin_id, enabled, confirmed))
        return CommandReceipt(True, ErrorCode.OK.value, "ok")

    def uninstall(self, plugin_id: str, *, confirmed: bool = False) -> CommandReceipt:
        self.uninstalls.append((plugin_id, confirmed))
        return CommandReceipt(True, ErrorCode.OK.value, "ok")


class Stage5ToolsUiDocsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_four_extension_templates_and_legacy_206_version_boundary(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for idx, kind in enumerate(projects_module.EXTENSION_TEMPLATE_KINDS):
                pid = f"tpl_{kind}_{idx}"
                proj = projects_module.scaffold_extension_project(
                    root / pid, pid, template_kind=kind, name=f"模板-{kind}"
                )
                current = projects_module.check_project_directory(proj)
                self.assertTrue(current.ok, current.problems)
                self.assertEqual(current.manifest.action_access_version, 1)
                self.assertEqual(current.manifest.action_access, {})
                self.assertEqual(current.manifest.requires_app, ">=2.3.0,<3.0.0")
                for old in ("2.0.5", "2.0.6", "2.2.2"):
                    self.assertFalse(projects_module.check_project_directory(proj, app_version=old).ok)
                # 对照 2.0.6 没有范围声明的旧模板，保留原扩展点最低版本判据。
                path = proj / "plugin.json"
                legacy = json.loads(path.read_text(encoding="utf-8"))
                del legacy["action_access"]
                legacy["requires_app"] = ">=2.0.6,<3.0.0"
                path.write_text(json.dumps(legacy), encoding="utf-8")
                chk206 = projects_module.check_project_directory(proj, app_version="2.0.6")
                self.assertTrue(chk206.ok, (kind, chk206.problems))
                self.assertEqual(chk206.manifest.requires_app, ">=2.0.6,<3.0.0")
                # 2.0.5 宿主必须拒绝要求 >=2.0.6 的扩展模板
                self.assertTrue(compat_module.requires_app_excludes_version(chk206.manifest.requires_app, "2.0.5"))

    def test_dual_project_isolated_trial_and_selftest_digest_invalidation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            host_dir = projects_module.scaffold_extension_project(
                root / "lab_host", "lab_host", template_kind="define_point", point_name="models"
            )
            # 贡献工程：向 lab_host:models 贡献一个乘 4 的计算项
            contrib_dir = root / "lab_contrib"
            contrib_dir.mkdir(parents=True)
            (contrib_dir / "plugin.json").write_text(
                json.dumps(
                    {
                        "manifest_version": 2,
                        "id": "lab_contrib",
                        "name": "贡献插件",
                        "version": "1.0.0",
                        "api_version": "2.0",
                        "requires_app": ">=2.0.6,<3.0.0",
                        "entry_point": "entry:Plugin",
                        "description": "向 lab_host:models 贡献测试方法",
                        "provides_services": [],
                        "consumes_services": [],
                        "contributes": {},
                        "extensions": {
                            "contributes": [
                                {
                                    "point": "lab_host:models",
                                    "id": "lab_contrib:quad",
                                    "version": "1.0",
                                    "accepts": ">=1,<2",
                                    "entry": "quad",
                                }
                            ]
                        },
                        "permissions": [],
                        "selftest": {"interaction": "tests/ui_selftest.py"},
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            (contrib_dir / "entry.py").write_text(
                "from bandscope.contracts.plugin import BandScopePlugin\n"
                "class Plugin(BandScopePlugin):\n"
                "    def activate(self, ctx):\n"
                "        ctx.extensions.register('lab_host:models', 'lab_contrib:quad', lambda v: float(v) * 4.0, version='1.0', accepts='>=1,<2')\n",
                encoding="utf-8",
            )
            (contrib_dir / "tests").mkdir(exist_ok=True)
            (contrib_dir / "tests" / "ui_selftest.py").write_text(
                "def run(driver):\n"
                "    host = driver.runtime.active_instance('lab_host')\n"
                "    assert host is not None\n"
                "    assert host.plugin.run_item('lab_contrib:quad', 3.0) == 12.0\n",
                encoding="utf-8",
            )
            # 更新 host 的交互自测，验证双工程联合加载并调用 contrib
            (host_dir / "tests" / "ui_selftest.py").write_text(
                "def run(driver):\n"
                "    host = driver.runtime.active_instance('lab_host')\n"
                "    assert host is not None\n"
                "    assert host.plugin.run_item('lab_contrib:quad', 5.0) == 20.0\n",
                encoding="utf-8",
            )

            # 1) 隔离双工程试用（反序传入也能正确加载，并可各自独立卸载）
            kernel = lifecycle.KernelRuntime(data_root=root / "kernel_data")
            try:
                trial = TrialManager(kernel)
                loaded = trial.load_many([contrib_dir, host_dir])
                self.assertTrue(loaded["ok"], loaded)
                host_inst = kernel.active_instance("lab_host")
                self.assertIsNotNone(host_inst)
                self.assertEqual(host_inst.plugin.run_item("lab_contrib:quad", 2.5), 10.0)
                # 独立卸载贡献方，宿主仍存活且目录同步移除
                end_contrib = trial.end("lab_contrib")
                self.assertTrue(end_contrib.ok)
                self.assertEqual(len(host_inst.plugin.list_items()), 0)
                self.assertTrue(trial.end("lab_host").ok)
            finally:
                kernel.shutdown()

            # 2) 双工程离屏子进程自测：同时绑定双方内容摘要与依赖版本，任一工程改动即作废
            report = selftest_runner.run_selftest(
                host_dir,
                companion_dirs=[contrib_dir],
                load_bundled=False,
                timeout=30.0,
            )
            self.assertTrue(report.passed, report.details)
            self.assertIn("lab_contrib", report.details["companion_digests"])
            self.assertEqual(report.details["dependency_versions"]["lab_host"], "1.0.0")
            self.assertEqual(report.details["dependency_versions"]["lab_contrib"], "1.0.0")
            self.assertTrue(
                selftest_runner.content_bound_passed(report, host_dir, companion_dirs=[contrib_dir])
            )
            # 修改伴随工程代码 -> 报告立刻失效！
            (contrib_dir / "entry.py").write_text(
                (contrib_dir / "entry.py").read_text(encoding="utf-8") + "\n# modified\n",
                encoding="utf-8",
            )
            self.assertFalse(
                selftest_runner.content_bound_passed(report, host_dir, companion_dirs=[contrib_dir])
            )

    def test_plugin_manager_ui_extension_details_impact_confirmation_and_live_refresh(self):
        backend = _FakeAdminBackend()
        prompts: List[Any] = []
        subscribers: Dict[str, List[Any]] = {}

        class _FakeShell:
            def subscribe(self, topic, fn):
                subscribers.setdefault(topic, []).append(fn)

                class _D:
                    def release(self):
                        if fn in subscribers.get(topic, []):
                            subscribers[topic].remove(fn)

                return _D()

        fake_ctx = _FakeShell()
        page = PluginManagerPage(
            fake_ctx,
            backend=backend,
            ctx=fake_ctx,
        )
        page._confirm_handler = lambda title, text: (prompts.append((title, text)) or True)
        try:
            # 1) 展示定义的扩展点、提供的功能、需要的依赖和恢复操作提示
            page.table.selectRow(0)
            page._update_installed_extension_details()
            host_text = page.installed_extension_details.text()
            self.assertIn("定义的扩展点：lab_host:models v1.0", host_text)

            page.table.selectRow(1)
            page._update_installed_extension_details()
            dep_text = page.installed_extension_details.text()
            self.assertIn("提供的功能：lab_dep:line（依赖已暂停）", dep_text)
            self.assertIn("恢复操作：", dep_text)

            # 2) 停用前调用 preview_impact 并区分整体暂停 / 单项不可用 / 运行中任务
            page._on_toggle("lab_host", True)
            self.assertEqual(backend.impact_calls[-1], ("lab_host", "disable"))
            self.assertTrue(prompts)
            confirm_text = prompts[-1][1]
            self.assertIn("将整体暂停以下依赖插件：lab_dep", confirm_text)
            self.assertIn("以下可选功能将变为单项不可用：lab_opt:m1", confirm_text)
            self.assertIn("1 个关联计算任务正在运行", confirm_text)
            self.assertEqual(backend.toggles[-1], ("lab_host", False, True))

            # 3) 订阅扩展与暂停/恢复事件并在关闭后释放
            page._subscribe_catalog_source_changes()
            for topic in (
                EVENT_KERNEL_EXTENSIONS_CHANGED,
                EVENT_KERNEL_PLUGIN_SUSPENDED,
                EVENT_KERNEL_PLUGIN_RESUMED,
            ):
                self.assertTrue(subscribers.get(topic), f"missing subscription for {topic}")
        finally:
            page.shutdown()
            for topic in (
                EVENT_KERNEL_EXTENSIONS_CHANGED,
                EVENT_KERNEL_PLUGIN_SUSPENDED,
                EVENT_KERNEL_PLUGIN_RESUMED,
            ):
                self.assertEqual(subscribers.get(topic, []), [])


if __name__ == "__main__":
    unittest.main()
