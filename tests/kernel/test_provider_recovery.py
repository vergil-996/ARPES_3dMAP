# -*- coding: utf-8 -*-
import json
import tempfile
import unittest
from pathlib import Path

from bandscope.contracts.errors import ErrorCode, NotAuthorizedError, StalePluginInstanceError
from bandscope.contracts.plugin import BandScopePlugin
from bandscope.kernel import discovery, provider_policy
from bandscope.kernel.caller import caller_scope
from bandscope.kernel.lifecycle import KernelRuntime
from bandscope.kernel.recovery import RecoveryManager
from tests.kernel._fixtures import consume_decl, make_bundled_environment

DEFAULT_CANVAS_SOURCE = """
from bandscope.contracts.plugin import BandScopePlugin


class _CanvasService:
    def __init__(self, plugin):
        self._plugin = plugin

    def health_check(self):
        return True

    def attached_views(self):
        return ("default",)

    def active_tool(self, view_id):
        return "default-recovered"

    def restored(self):
        return self._plugin.restored_state


class Plugin(BandScopePlugin):
    def __init__(self):
        self.restored_state = None

    def activate(self, ctx):
        self.service = _CanvasService(self)
        ctx.register_service("core.canvas", self.service, version="2.0")

    def export_state(self):
        return {"schema_version": 1, "marker": "from-default"}

    def restore_state(self, state):
        self.restored_state = dict(state)
"""

ALT_CANVAS_SOURCE = """
from bandscope.contracts.errors import CoreServiceFatalError, ErrorCode
from bandscope.contracts.plugin import BandScopePlugin


class _CanvasService:
    def health_check(self):
        return True

    def attached_views(self):
        return ("alt",)

    def active_tool(self, view_id):
        raise CoreServiceFatalError(ErrorCode.ACTIVATION_FAILED, "alt exploded")


class Plugin(BandScopePlugin):
    def activate(self, ctx):
        ctx.register_service("core.canvas", _CanvasService(), version="2.0")

    def export_state(self):
        return {"schema_version": 1, "marker": "from-alt"}

    def restore_state(self, state):
        pass
"""

ALT_FAIL_SOURCE = """
from bandscope.contracts.plugin import BandScopePlugin


class Plugin(BandScopePlugin):
    def activate(self, ctx):
        ctx.register_service("core.canvas", object(), version="2.0")
        raise RuntimeError("alt startup exploded")
"""

ALT_UNHEALTHY_SOURCE = ALT_CANVAS_SOURCE.replace(
    "    def health_check(self):\n        return True",
    "    def health_check(self):\n        return False",
)

CONSUMER_SOURCE = """
from bandscope.contracts.plugin import BandScopePlugin


class _ConsumerService:
    def __init__(self, proxy):
        self._proxy = proxy

    def health_check(self):
        return True

    def canvas_tag(self):
        return self._proxy.attached_views()[0]

    def trigger_fatal(self):
        return self._proxy.active_tool("probe-view")


class Plugin(BandScopePlugin):
    def activate(self, ctx):
        self.proxy = ctx.get_service("core.canvas")
        ctx.register_service("svc.consumer", _ConsumerService(self.proxy), version="1.0")
"""


def build_env(tmp: Path, *, alt_source: str = ALT_CANVAS_SOURCE) -> dict:
    return make_bundled_environment(
        tmp,
        [
            {
                "id": "builtin.canvas_default",
                "directory": "canvas_default",
                "provides": ["core.canvas"],
                "entry_source": DEFAULT_CANVAS_SOURCE,
            },
            {
                "id": "builtin.canvas_alt",
                "directory": "canvas_alt",
                "provides": ["core.canvas"],
                "entry_source": alt_source,
            },
            {
                "id": "builtin.consumer",
                "directory": "consumer",
                "provides": ["svc.consumer"],
                "consumes": [consume_decl("core.canvas")],
                "entry_source": CONSUMER_SOURCE,
            },
        ],
        [{"service_id": "core.canvas", "required": True, "default_provider": "builtin.canvas_default"}],
    )


def make_runtime(tmp: Path, env: dict) -> KernelRuntime:
    return KernelRuntime(
        data_root=tmp / "data",
        builtin_root=env["builtin_root"],
        product_manifest_path=env["product_manifest_path"],
    )


def switch_to_alt(runtime: KernelRuntime, env: dict):
    product = discovery.load_product_manifest(env["product_manifest_path"])
    policy = runtime.configure_policy(product.defaults)
    receipt = policy.switch_provider(
        "core.canvas",
        "builtin.canvas_alt",
        actor="settings_ui",
        ui_confirmed=True,
    )
    assert receipt.ok, receipt.message
    return policy


class ProviderPolicyTests(unittest.TestCase):
    def test_explicit_switch_requires_settings_ui_confirmation_and_persists(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = build_env(Path(tmp))
            runtime = make_runtime(Path(tmp), env)
            try:
                receipt = runtime.boot()
                self.assertTrue(receipt.ok, receipt.to_dict())
                self.assertEqual(runtime.services.owner_of("core.canvas"), "builtin.canvas_default")
                self.assertEqual(runtime.services.lookup("svc.consumer").canvas_tag(), "default")
                policy = runtime.policy
                self.assertIsNotNone(policy)
                candidates = provider_policy.list_core_provider_candidates(
                    runtime._catalog_manifests().values(), "core.canvas"
                )
                self.assertEqual(candidates, ("builtin.canvas_alt", "builtin.canvas_default"))

                for actor in ("agent", "mcp", "plugin", "system", ""):
                    denied = policy.switch_provider(
                        "core.canvas", "builtin.canvas_alt", actor=actor, ui_confirmed=True, candidates=candidates
                    )
                    self.assertFalse(denied.ok, msg=actor)
                    self.assertEqual(denied.code, ErrorCode.NOT_AUTHORIZED.value, msg=actor)
                unconfirmed = policy.switch_provider(
                    "core.canvas", "builtin.canvas_alt", actor="settings_ui", ui_confirmed=False, candidates=candidates
                )
                self.assertFalse(unconfirmed.ok)
                self.assertEqual(unconfirmed.code, ErrorCode.CONFIRMATION_REQUIRED.value)
                invalid = policy.switch_provider(
                    "core.canvas", "builtin.not_a_provider", actor="settings_ui", ui_confirmed=True, candidates=candidates
                )
                self.assertFalse(invalid.ok)
                self.assertEqual(invalid.code, ErrorCode.PROVIDER_CONFLICT.value)
                self.assertEqual(runtime.services.owner_of("core.canvas"), "builtin.canvas_default")

                switched = policy.switch_provider(
                    "core.canvas", "builtin.canvas_alt", actor="settings_ui", ui_confirmed=True, candidates=candidates
                )
                self.assertTrue(switched.ok, switched.message)
                self.assertTrue(switched.persisted)
                self.assertEqual(policy.effective_provider("core.canvas"), "builtin.canvas_alt")
                config_path = runtime.state_dir / "config.json"
                config = json.loads(config_path.read_text(encoding="utf-8"))
                self.assertEqual(config["core_providers"]["core.canvas"], "builtin.canvas_alt")
                statuses = {item["service_id"]: item for item in runtime.core_service_status()}
                self.assertEqual(statuses["core.canvas"]["selected_provider"], "builtin.canvas_alt")
                self.assertTrue(statuses["core.canvas"]["overridden"])
                self.assertEqual(statuses["core.canvas"]["active_provider"], "builtin.canvas_default")
            finally:
                runtime.shutdown()

            # 新运行时读取持久化配置并激活替代提供者。
            runtime2 = make_runtime(Path(tmp), env)
            try:
                receipt2 = runtime2.boot()
                self.assertTrue(receipt2.ok, receipt2.to_dict())
                self.assertIn("builtin.canvas_alt", receipt2.activated)
                self.assertNotIn("builtin.canvas_default", receipt2.activated)
                self.assertEqual(runtime2.services.owner_of("core.canvas"), "builtin.canvas_alt")
                self.assertEqual(runtime2.services.lookup("svc.consumer").canvas_tag(), "alt")
                reset = runtime2.policy.reset_to_default("core.canvas", ui_confirmed=True)
                self.assertTrue(reset.ok, reset.message)
                self.assertEqual(runtime2.policy.effective_provider("core.canvas"), "builtin.canvas_default")
            finally:
                runtime2.shutdown()

            runtime3 = make_runtime(Path(tmp), env)
            try:
                receipt3 = runtime3.boot()
                self.assertTrue(receipt3.ok, receipt3.to_dict())
                self.assertEqual(runtime3.services.owner_of("core.canvas"), "builtin.canvas_default")
            finally:
                runtime3.shutdown()

    def test_plugin_context_does_not_expose_provider_policy(self):
        with tempfile.TemporaryDirectory() as tmp:
            runtime = KernelRuntime(data_root=Path(tmp) / "data")
            try:
                self.assertIsNone(runtime.services.lookup("core.provider_policy"))
                self.assertIsNone(runtime.services.lookup("core.core_providers"))
            finally:
                runtime.shutdown()


class RecoveryFallbackTests(unittest.TestCase):
    def test_startup_exception_quarantines_provider_and_falls_back(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            env = build_env(base, alt_source=ALT_FAIL_SOURCE)
            runtime = make_runtime(base, env)
            try:
                switch_to_alt(runtime, env)
                receipt = runtime.boot()
                self.assertTrue(receipt.ok, receipt.to_dict())
                self.assertFalse(receipt.safe_mode)
                self.assertEqual(receipt.quarantined, (("core.canvas", "builtin.canvas_alt"),))
                self.assertIn("builtin.canvas_default", receipt.activated)
                self.assertNotIn("builtin.canvas_alt", receipt.activated)
                self.assertEqual(runtime.services.owner_of("core.canvas"), "builtin.canvas_default")
                self.assertEqual(runtime.services.lookup("svc.consumer").canvas_tag(), "default")
                self.assertTrue(runtime.recovery.is_quarantined("core.canvas", "builtin.canvas_alt"))
                entry = runtime.recovery.quarantine_entry("core.canvas", "builtin.canvas_alt")
                self.assertEqual(entry.source, "startup_exception")
                self.assertIn("alt startup exploded", entry.summary)
                self.assertIsNone(runtime.policy.override_of("core.canvas"))
                self.assertFalse(runtime.recovery.boot_sentinel_path.exists())
                self.assertTrue(any("已自动隔离并回退" in notice.message for notice in receipt.notices))
                self.assertIsNone(runtime.active_instance("builtin.canvas_alt"))
                self.assertNotIn("core.canvas", [e.service_id for e in runtime.services.entries() if e.owner_plugin_id == "builtin.canvas_alt"])
                config = json.loads((runtime.state_dir / "config.json").read_text(encoding="utf-8"))
                self.assertEqual(config["core_providers"], {})
            finally:
                runtime.shutdown()

            runtime2 = make_runtime(base, env)
            try:
                receipt2 = runtime2.boot()
                self.assertTrue(receipt2.ok, receipt2.to_dict())
                self.assertEqual(receipt2.quarantined, ())
                self.assertEqual(runtime2.services.owner_of("core.canvas"), "builtin.canvas_default")
            finally:
                runtime2.shutdown()

    def test_startup_health_failure_quarantines_and_falls_back(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            env = build_env(base, alt_source=ALT_UNHEALTHY_SOURCE)
            runtime = make_runtime(base, env)
            try:
                switch_to_alt(runtime, env)
                receipt = runtime.boot()
                self.assertTrue(receipt.ok, receipt.to_dict())
                self.assertEqual(receipt.quarantined, (("core.canvas", "builtin.canvas_alt"),))
                entry = runtime.recovery.quarantine_entry("core.canvas", "builtin.canvas_alt")
                self.assertEqual(entry.source, "startup_health")
                self.assertEqual(runtime.services.owner_of("core.canvas"), "builtin.canvas_default")
                self.assertEqual(runtime.services.lookup("svc.consumer").canvas_tag(), "default")
                self.assertIsNone(runtime.policy.override_of("core.canvas"))
            finally:
                runtime.shutdown()

    def test_leftover_boot_sentinel_quarantines_on_next_boot_without_loop(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            env = build_env(base)
            runtime1 = make_runtime(base, env)
            try:
                switch_to_alt(runtime1, env)
            finally:
                runtime1.shutdown()
            state_dir = base / "data" / "kernel"
            recovery = RecoveryManager(state_dir)
            recovery.write_boot_sentinel([("core.canvas", "builtin.canvas_alt")])
            self.assertTrue(recovery.boot_sentinel_path.exists())
            sentinel_payload = json.loads(recovery.boot_sentinel_path.read_text(encoding="utf-8"))
            self.assertEqual(sentinel_payload["service_id"], "core.canvas")
            self.assertEqual(sentinel_payload["plugin_id"], "builtin.canvas_alt")

            runtime2 = make_runtime(base, env)
            try:
                receipt = runtime2.boot()
                self.assertTrue(receipt.ok, receipt.to_dict())
                self.assertEqual(receipt.quarantined, (("core.canvas", "builtin.canvas_alt"),))
                entry = runtime2.recovery.quarantine_entry("core.canvas", "builtin.canvas_alt")
                self.assertEqual(entry.source, "boot_sentinel")
                self.assertIn("原生硬崩溃", entry.reason)
                self.assertEqual(runtime2.services.owner_of("core.canvas"), "builtin.canvas_default")
                self.assertEqual(runtime2.services.lookup("svc.consumer").canvas_tag(), "default")
                self.assertFalse(recovery.boot_sentinel_path.exists())
                self.assertIsNone(runtime2.policy.override_of("core.canvas"))
                self.assertTrue(any("上次启动" in notice.message for notice in receipt.notices))
                config = json.loads((runtime2.state_dir / "config.json").read_text(encoding="utf-8"))
                self.assertEqual(config["core_providers"], {})
            finally:
                runtime2.shutdown()

            runtime3 = make_runtime(base, env)
            try:
                receipt3 = runtime3.boot()
                self.assertTrue(receipt3.ok, receipt3.to_dict())
                self.assertEqual(receipt3.quarantined, ())
                self.assertFalse(any("上次启动" in notice.message for notice in receipt3.notices))
                self.assertEqual(runtime3.services.owner_of("core.canvas"), "builtin.canvas_default")
            finally:
                runtime3.shutdown()

    def test_runtime_fatal_error_transactionally_falls_back_to_default(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            env = build_env(base)
            runtime = make_runtime(base, env)
            try:
                switch_to_alt(runtime, env)
                receipt = runtime.boot()
                self.assertTrue(receipt.ok, receipt.to_dict())
                self.assertEqual(runtime.services.owner_of("core.canvas"), "builtin.canvas_alt")
                consumer = runtime.services.lookup("svc.consumer")
                self.assertEqual(consumer.canvas_tag(), "alt")
                alt_instance = runtime.active_instance("builtin.canvas_alt")
                self.assertIsNotNone(alt_instance)

                # 运行期致命错误：代理捕获 CoreServiceFatalError → 内核事务性回退 → 重试默认提供者。
                result = consumer.trigger_fatal()
                self.assertEqual(result, "default-recovered")
                self.assertFalse(alt_instance.active)
                self.assertEqual(runtime.services.owner_of("core.canvas"), "builtin.canvas_default")
                self.assertEqual(consumer.canvas_tag(), "default")
                default_service = runtime.services.lookup("core.canvas")
                self.assertEqual(default_service.restored(), {"schema_version": 1, "marker": "from-alt"})
                self.assertTrue(runtime.recovery.is_quarantined("core.canvas", "builtin.canvas_alt"))
                entry = runtime.recovery.quarantine_entry("core.canvas", "builtin.canvas_alt")
                self.assertEqual(entry.source, "runtime_fatal")
                self.assertIn("alt exploded", entry.error)
                self.assertIsNone(runtime.policy.override_of("core.canvas"))
                notices = runtime.recovery.notices()
                self.assertTrue(any("已自动隔离并回退" in notice.message for notice in notices))
                latest = [n for n in notices if n.service_id == "core.canvas"][-1]
                self.assertEqual(latest.details.get("fallback_plugin_id"), "builtin.canvas_default")
                self.assertEqual(latest.details.get("reenable_plugin_id"), "builtin.canvas_alt")
            finally:
                runtime.shutdown()

    def test_consecutive_health_failures_trigger_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            env = build_env(base)
            runtime = make_runtime(base, env)
            try:
                switch_to_alt(runtime, env)
                receipt = runtime.boot()
                self.assertTrue(receipt.ok, receipt.to_dict())
                self.assertEqual(runtime.services.owner_of("core.canvas"), "builtin.canvas_alt")
                runtime.health_failure_threshold = 2
                self.assertIsNone(runtime.record_provider_health_failure("core.canvas"))
                runtime.record_provider_health_success("core.canvas")
                self.assertIsNone(runtime.record_provider_health_failure("core.canvas"))
                fallback = runtime.record_provider_health_failure("core.canvas", error=RuntimeError("unhealthy"))
                self.assertIsNotNone(fallback)
                self.assertTrue(fallback.ok, fallback.message)
                self.assertEqual(runtime.services.owner_of("core.canvas"), "builtin.canvas_default")
                entry = runtime.recovery.quarantine_entry("core.canvas", "builtin.canvas_alt")
                self.assertEqual(entry.source, "health_threshold")
                self.assertEqual(runtime.services.lookup("svc.consumer").canvas_tag(), "default")
            finally:
                runtime.shutdown()

    def test_default_provider_fatal_error_cannot_fallback_to_itself(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            env = build_env(base)
            runtime = make_runtime(base, env)
            try:
                receipt = runtime.boot()
                self.assertTrue(receipt.ok, receipt.to_dict())
                fallback = runtime.fallback_core_provider("core.canvas")
                self.assertFalse(fallback.ok)
                self.assertEqual(fallback.code, ErrorCode.PROVIDER_CONFLICT.value)
                self.assertTrue(any("默认提供者" in notice.message for notice in runtime.recovery.notices()))
            finally:
                runtime.shutdown()

    def test_corrupt_product_manifest_enters_safe_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            builtin_root = base / "builtin"
            builtin_root.mkdir()
            (builtin_root / "product_manifest.json").write_text("{broken", encoding="utf-8")
            runtime = KernelRuntime(data_root=base / "data", builtin_root=builtin_root)
            try:
                receipt = runtime.boot()
                self.assertFalse(receipt.ok)
                self.assertTrue(receipt.safe_mode)
                self.assertEqual(receipt.code, ErrorCode.MANIFEST_INVALID.value)
            finally:
                runtime.shutdown()


class KernelServiceBoundaryTests(unittest.TestCase):
    def test_provider_services_split_status_and_authorized_admin(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            env = build_env(base)
            runtime = make_runtime(base, env)
            try:
                receipt = runtime.boot()
                self.assertTrue(receipt.ok, receipt.to_dict())
                self.assertIsNone(runtime.services.lookup("kernel.provider_policy"))
                status = runtime.services.lookup("kernel.provider_status")
                admin = runtime.services.lookup("kernel.provider_admin")
                owners = runtime.services.lookup("kernel.extension_owners")
                self.assertIsNotNone(status)
                self.assertIsNotNone(admin)
                self.assertIsNotNone(owners)
                self.assertFalse(hasattr(status, "switch_provider"))
                self.assertFalse(hasattr(status, "reset_to_default"))
                self.assertFalse(hasattr(status, "clear_quarantine"))
                self.assertFalse(hasattr(status, "policy"))
                snapshot = status.snapshot()
                self.assertEqual(len(snapshot), 1)
                self.assertIn("candidates", snapshot[0])
                self.assertIn("quarantined_candidates", snapshot[0])
                self.assertEqual(runtime.services.owner_of("kernel.provider_admin"), "kernel")

                class _Rogue(BandScopePlugin):
                    def activate(self, ctx):
                        self.status = ctx.get_service("kernel.provider_status")
                        self.admin = ctx.get_service("kernel.provider_admin")
                        self.owner_item = {"probe": 1}
                        ctx.contribute("ext.owner.probe", self.owner_item)

                rogue = _Rogue()
                rogue_instance = runtime.activate_plugin_object(
                    rogue, plugin_id="p.rogue"
                )
                with caller_scope("builtin.canvas_default"):
                    self.assertEqual(
                        owners.contribution_owner("ext.owner.probe", rogue.owner_item),
                        "p.rogue",
                    )
                # 直接调用原始服务（无调用方上下文）必须被拒绝。
                with self.assertRaises(NotAuthorizedError):
                    owners.contribution_owner("ext.owner.probe", rogue.owner_item)
                for receipt_obj in (
                    rogue.admin.switch_provider(
                        "core.canvas", "builtin.canvas_alt", ui_confirmed=True
                    ),
                    rogue.admin.reset_to_default("core.canvas", ui_confirmed=True),
                    rogue.admin.clear_quarantine("core.canvas", "builtin.canvas_alt"),
                ):
                    self.assertFalse(receipt_obj.ok)
                    self.assertEqual(receipt_obj.code, ErrorCode.NOT_AUTHORIZED.value)
                self.assertIsNone(getattr(rogue.status, "policy", None))
                with self.assertRaises(AttributeError):
                    getattr(rogue.status, "_runtime")
                with self.assertRaises(AttributeError):
                    getattr(rogue.admin, "_runtime")
                self.assertFalse((runtime.state_dir / "config.json").exists())

                class _Shell(BandScopePlugin):
                    def activate(self, ctx):
                        self.admin = ctx.get_service("kernel.provider_admin")

                shell = _Shell()
                runtime.activate_plugin_object(shell, plugin_id="builtin.shell")
                allowed = shell.admin.switch_provider(
                    "core.canvas", "builtin.canvas_alt", ui_confirmed=True
                )
                self.assertTrue(allowed.ok, allowed.message)
                self.assertTrue(allowed.persisted)
                reset = shell.admin.reset_to_default("core.canvas", ui_confirmed=True)
                self.assertTrue(reset.ok, reset.message)
                cleared = shell.admin.clear_quarantine(
                    "core.canvas", "builtin.canvas_alt"
                )
                self.assertTrue(cleared.ok, cleared.message)
                rogue_instance.deactivate()
                with self.assertRaises(StalePluginInstanceError):
                    rogue.admin.switch_provider(
                        "core.canvas", "builtin.canvas_alt", ui_confirmed=True
                    )
            finally:
                runtime.shutdown()


if __name__ == "__main__":
    unittest.main()
