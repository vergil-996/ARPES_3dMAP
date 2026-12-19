# -*- coding: utf-8 -*-
"""插件不兼容与崩溃防护测试（P0 / P1 / P2）。"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from bandscope.contracts.plugin import PluginOrigin
from bandscope.kernel import bootstrap, projects, selftest_runner
from bandscope.kernel.lifecycle import KernelRuntime, resolve_activation_order
from bandscope.kernel.recovery import RecoveryManager
from tests.kernel._fixtures import ext_decl, make_bundled_environment, manifest_for, write_plugin

OK_PLUGIN_SOURCE = """
from bandscope.contracts.plugin import BandScopePlugin


class Plugin(BandScopePlugin):
    def activate(self, ctx):
        ctx.register_service("svc.ok", object(), version="1.0")
"""

SYS_EXIT_PLUGIN_SOURCE = """
import sys
from bandscope.contracts.plugin import BandScopePlugin


class Plugin(BandScopePlugin):
    def activate(self, ctx):
        sys.exit(1)
"""

FAIL_ACTIVATE_TEMPLATE = """
from bandscope.contracts.plugin import BandScopePlugin


class Plugin(BandScopePlugin):
    def activate(self, ctx):
        raise RuntimeError("boom-{idx}")
"""


class PhasedBootAndSentinelTests(unittest.TestCase):
    def test_eight_broken_external_plugins_do_not_block_builtin_or_good_external(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            env = make_bundled_environment(
                base,
                [
                    {
                        "id": "builtin.core_ok",
                        "directory": "core_ok",
                        "provides": ["core.shell"],
                        "entry_source": (
                            "from bandscope.contracts.plugin import BandScopePlugin\n"
                            "class _S:\n"
                            "    def health_check(self): return True\n"
                            "class Plugin(BandScopePlugin):\n"
                            "    def activate(self, ctx):\n"
                            "        ctx.register_service('core.shell', _S(), version='2.0')\n"
                        ),
                    }
                ],
                [{"service_id": "core.shell", "required": True, "default_provider": "builtin.core_ok"}],
            )
            ext_root = base / "ext"
            ext_root.mkdir(parents=True, exist_ok=True)
            for idx in range(8):
                write_plugin(
                    ext_root,
                    f"ext.bad_{idx}",
                    directory=f"bad_{idx}",
                    entry_source=FAIL_ACTIVATE_TEMPLATE.format(idx=idx),
                )
            write_plugin(
                ext_root,
                "ext.exit_bomb",
                directory="exit_bomb",
                entry_source=SYS_EXIT_PLUGIN_SOURCE,
            )
            write_plugin(
                ext_root,
                "ext.zzz_good",
                directory="zzz_good",
                entry_source=OK_PLUGIN_SOURCE,
            )

            runtime = KernelRuntime(
                data_root=base / "data",
                builtin_root=env["builtin_root"],
                product_manifest_path=env["product_manifest_path"],
                external_plugin_roots=[ext_root],
            )
            try:
                receipt = runtime.boot()
                self.assertTrue(receipt.ok, receipt.to_dict())
                self.assertFalse(receipt.safe_mode)
                self.assertIn("builtin.core_ok", receipt.activated)
                self.assertIn("ext.zzz_good", receipt.activated)
                self.assertNotIn("ext.exit_bomb", receipt.activated)
                self.assertFalse(runtime.recovery.boot_sentinel_path.exists())
            finally:
                runtime.shutdown()

    def test_leftover_external_sentinel_disables_plugin_on_next_boot(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            env = make_bundled_environment(base, [], [])
            data_root = base / "data"
            ext_root = base / "ext"
            ext_dir = write_plugin(
                ext_root,
                "ext.crasher",
                directory="crasher",
                entry_source=OK_PLUGIN_SOURCE,
            )
            # Simulate installed external plugin inside PluginStore.
            runtime0 = KernelRuntime(
                data_root=data_root,
                builtin_root=env["builtin_root"],
                product_manifest_path=env["product_manifest_path"],
            )
            entry = runtime0.plugin_store.add(
                "ext.crasher",
                "1.0.0",
                ext_dir,
                enabled=True,
                origin=PluginOrigin.LOCAL_UNSIGNED,
            )
            self.assertTrue(entry.enabled)
            runtime0.shutdown()

            # Write leftover external sentinel simulating hard crash / qFatal.
            recovery = RecoveryManager(data_root / "kernel")
            recovery.write_boot_sentinel(external_plugins=["ext.crasher"])
            self.assertTrue(recovery.boot_sentinel_path.exists())

            runtime = KernelRuntime(
                data_root=data_root,
                builtin_root=env["builtin_root"],
                product_manifest_path=env["product_manifest_path"],
            )
            try:
                receipt = runtime.boot()
                self.assertTrue(receipt.ok, receipt.to_dict())
                self.assertNotIn("ext.crasher", receipt.activated)
                self.assertIn(("external.plugin", "ext.crasher"), receipt.quarantined)
                updated_state = runtime.plugin_store.read_state()
                self.assertFalse(updated_state.entries["ext.crasher"].enabled)
                self.assertTrue(any("已自动停用外部插件 ext.crasher" in n.message for n in receipt.notices))
            finally:
                runtime.shutdown()

    def test_defer_sentinel_clear_keeps_sentinel_until_cleared(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            env = make_bundled_environment(base, [], [])
            ext_root = base / "ext"
            write_plugin(
                ext_root,
                "ext.good",
                directory="good",
                entry_source=OK_PLUGIN_SOURCE,
            )
            runtime = KernelRuntime(
                data_root=base / "data",
                builtin_root=env["builtin_root"],
                product_manifest_path=env["product_manifest_path"],
                external_plugin_roots=[ext_root],
            )
            try:
                receipt = runtime.boot(defer_sentinel_clear=True)
                self.assertTrue(receipt.ok)
                self.assertTrue(runtime.recovery.boot_sentinel_path.exists())
                check = runtime.recovery.check_boot_sentinel()
                self.assertIn("ext.good", check.external_plugins)
                runtime.recovery.clear_boot_sentinel()
                self.assertFalse(runtime.recovery.boot_sentinel_path.exists())
            finally:
                runtime.shutdown()

    def test_missing_required_core_service_enters_safe_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            env = make_bundled_environment(
                base,
                [
                    {
                        "id": "builtin.shell",
                        "directory": "shell",
                        "provides": ["core.shell"],
                        "entry_source": (
                            "from bandscope.contracts.plugin import BandScopePlugin\n"
                            "class Plugin(BandScopePlugin):\n"
                            "    def activate(self, ctx): pass\n"
                        ),
                    }
                ],
                [{"service_id": "core.shell", "required": True, "default_provider": "builtin.shell"}],
            )
            runtime = KernelRuntime(
                data_root=base / "data",
                builtin_root=env["builtin_root"],
                product_manifest_path=env["product_manifest_path"],
            )
            try:
                receipt = runtime.boot()
                self.assertFalse(receipt.ok)
                self.assertTrue(receipt.safe_mode, receipt.to_dict())
                self.assertIn("core.shell", receipt.pending_core, receipt.to_dict())
            finally:
                runtime.shutdown()

    def test_conflict_blame_prefers_external_over_builtin(self):
        ext_m = manifest_for("aaa_external", provides=(ext_decl("svc.shared"),), origin=PluginOrigin.LOCAL_UNSIGNED)
        builtin_m = manifest_for("builtin.shared", provides=(ext_decl("svc.shared"),), origin=PluginOrigin.BUNDLED)
        plan = resolve_activation_order([ext_m, builtin_m])
        self.assertFalse(plan.ok)
        self.assertEqual(plan.blame, ("aaa_external",))

    def test_no_external_plugins_flag_skips_external(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            env = make_bundled_environment(base, [], [])
            ext_root = base / "ext"
            write_plugin(
                ext_root,
                "ext.skip_me",
                directory="skip_me",
                entry_source=OK_PLUGIN_SOURCE,
            )
            runtime = KernelRuntime(
                data_root=base / "data",
                builtin_root=env["builtin_root"],
                product_manifest_path=env["product_manifest_path"],
                external_plugin_roots=[ext_root],
                load_external_plugins=False,
            )
            try:
                receipt = runtime.boot()
                self.assertTrue(receipt.ok)
                self.assertNotIn("ext.skip_me", receipt.activated)
            finally:
                runtime.shutdown()


class ExcepthookAndRecoveryButtonTests(unittest.TestCase):
    def test_excepthook_intercepts_plugin_error_and_auto_disables(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            env = make_bundled_environment(base, [], [])
            data_root = base / "data"
            ext_root = base / "ext"
            ext_dir = write_plugin(
                ext_root,
                "ext.noisy",
                directory="noisy",
                entry_source=(
                    "from bandscope.contracts.plugin import BandScopePlugin\n"
                    "class Plugin(BandScopePlugin):\n"
                    "    def activate(self, ctx): pass\n"
                    "    def explode(self): raise ValueError('slot boom')\n"
                ),
            )
            runtime = KernelRuntime(
                data_root=data_root,
                builtin_root=env["builtin_root"],
                product_manifest_path=env["product_manifest_path"],
            )
            runtime.plugin_store.add("ext.noisy", "1.0.0", ext_dir, enabled=True, origin=PluginOrigin.LOCAL_UNSIGNED)
            receipt = runtime.boot()
            self.assertTrue(receipt.ok)
            inst = runtime.active_instance("ext.noisy")
            self.assertIsNotNone(inst)
            hook = bootstrap.install_qt_excepthook(runtime, auto_disable_threshold=2)
            try:
                for _ in range(2):
                    try:
                        inst.plugin.explode()
                    except ValueError:
                        hook(*sys.exc_info())
                state = runtime.plugin_store.read_state()
                self.assertFalse(state.entries["ext.noisy"].enabled)
                self.assertTrue(any("连续发生未捕获异常" in n.message for n in runtime.recovery.notices()))
            finally:
                bootstrap.uninstall_qt_excepthook()
                runtime.shutdown()

    def test_disable_all_external_button_in_safe_recovery_window(self):
        from PyQt5 import QtWidgets

        app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
        self.assertIsNotNone(app)
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            ext_dir = write_plugin(
                base / "ext",
                "ext.one",
                directory="one",
                entry_source=OK_PLUGIN_SOURCE,
            )
            runtime = KernelRuntime(data_root=base / "data")
            runtime.plugin_store.add("ext.one", "1.0.0", ext_dir, enabled=True, origin=PluginOrigin.LOCAL_UNSIGNED)
            runtime.recovery.write_boot_sentinel(external_plugins=["ext.one"])
            try:
                window = bootstrap.build_safe_recovery_window("boom", runtime)
                btn = window.findChild(QtWidgets.QPushButton, "safe_recovery_disable_external_button")
                self.assertIsNotNone(btn)
                btn.click()
                self.assertFalse(runtime.plugin_store.read_state().entries["ext.one"].enabled)
                self.assertFalse(runtime.recovery.boot_sentinel_path.exists())
                window.close()
            finally:
                runtime.shutdown()


class AstChecksAndSelftestSmokeTests(unittest.TestCase):
    def test_ast_safety_blocks_sys_exit_and_legacy_imports_and_warns_hooks(self):
        with tempfile.TemporaryDirectory() as tmp:
            proj = write_plugin(
                Path(tmp) / "projects",
                "ext.unsafe",
                directory="ext.unsafe",
                entry_source=(
                    "import sys\n"
                    "import plugin_api\n"
                    "from bandscope.contracts.plugin import BandScopePlugin\n"
                    "class Plugin(BandScopePlugin):\n"
                    "    def activate(self, ctx):\n"
                    "        sys.excepthook = lambda *a: None\n"
                    "        sys.exit(0)\n"
                ),
            )
            check = projects.check_project_directory(proj, expected_plugin_id="ext.unsafe")
            self.assertFalse(check.ok)
            joined = "\n".join(check.problems)
            self.assertIn("plugin_api", joined)
            self.assertIn("sys.exit", joined)
            self.assertTrue(any("sys.excepthook" in w for w in check.warnings))

    def test_frozen_selftest_child_command_uses_flag(self):
        with mock.patch.object(sys, "frozen", True, create=True):
            cmd = selftest_runner._selftest_child_command(Path("cfg.json"))
        self.assertEqual(cmd[1:], ["--selftest-child", "cfg.json"])
        with mock.patch.object(sys, "frozen", False, create=True):
            cmd_src = selftest_runner._selftest_child_command(Path("cfg.json"))
        self.assertEqual(cmd_src[1:3], ["-m", "bandscope.kernel._selftest_child"])

    def test_default_smoke_runs_when_ui_selftest_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            proj = write_plugin(
                Path(tmp) / "projects",
                "ext.smoke_ok",
                directory="ext.smoke_ok",
                entry_source=OK_PLUGIN_SOURCE,
            )
            report = selftest_runner.run_selftest(proj, load_bundled=False, timeout=20)
            self.assertTrue(report.static_check_passed)
            self.assertEqual(report.details["numeric_state"], "not_run")
            self.assertEqual(report.details["interaction_state"], "not_run")
            self.assertEqual(report.details["smoke_state"], "passed", report.details)

    def test_default_smoke_catches_activation_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            proj = write_plugin(
                Path(tmp) / "projects",
                "ext.smoke_bad",
                directory="ext.smoke_bad",
                entry_source=FAIL_ACTIVATE_TEMPLATE.format(idx=0),
            )
            report = selftest_runner.run_selftest(proj, load_bundled=False, timeout=20)
            self.assertTrue(report.static_check_passed)
            self.assertEqual(report.details["smoke_state"], "failed")
            self.assertIn("boom-0", report.details["smoke_error"])

    def test_bootstrap_selftest_child_route_no_qt(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "cfg.json"
            res = Path(tmp) / "res.json"
            cfg.write_text(json.dumps({"mode": "unknown", "result_path": str(res)}), encoding="utf-8")
            rc = bootstrap.main(["--selftest-child", str(cfg)])
            self.assertEqual(rc, 1)
            payload = json.loads(res.read_text(encoding="utf-8"))
            self.assertFalse(payload["ok"])


if __name__ == "__main__":
    unittest.main()
