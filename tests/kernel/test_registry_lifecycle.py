# -*- coding: utf-8 -*-
import tempfile
import unittest
from pathlib import Path

from bandscope.contracts.errors import ErrorCode, StalePluginInstanceError
from bandscope.contracts.plugin import BandScopePlugin, Disposable, PluginOrigin
from bandscope.kernel import discovery, lifecycle, manifest
from bandscope.kernel.lifecycle import (
    KernelRuntime,
    resolve_activation_order,
    select_active_manifests,
)
from tests.kernel._fixtures import core_decl, ext_decl, manifest_for, write_plugin, consume_decl


STATE_PLUGIN_SOURCE = """
from bandscope.contracts.plugin import BandScopePlugin


class _StateService:
    def __init__(self, plugin):
        self._plugin = plugin

    def health_check(self):
        return True

    def get(self):
        return self._plugin.value

    def set(self, value):
        self._plugin.value = value


class Plugin(BandScopePlugin):
    def __init__(self):
        self.value = 0

    def activate(self, ctx):
        self.ctx = ctx
        ctx.register_service("svc.state", _StateService(self), version="1.0")

    def export_state(self):
        return {"schema_version": 1, "value": self.value}

    def restore_state(self, state):
        self.value = int(state.get("value", 0))
"""

RESTORE_FAIL_SOURCE = STATE_PLUGIN_SOURCE.replace(
    '        self.value = int(state.get("value", 0))',
    '        raise RuntimeError("restore boom")',
)

INVALID_STATE_SOURCE = STATE_PLUGIN_SOURCE.replace(
    '        return {"schema_version": 1, "value": self.value}',
    '        return {"value": self.value}',
)

GOOD_ROLLBACK_SOURCE = """
from bandscope.contracts.plugin import BandScopePlugin


class _Svc:
    def health_check(self):
        return True

    def marker(self):
        return "good"


class Plugin(BandScopePlugin):
    def activate(self, ctx):
        ctx.register_service("svc.rollback", _Svc(), version="1.0")
"""

BAD_ROLLBACK_SOURCE = """
from bandscope.contracts.plugin import BandScopePlugin


class Plugin(BandScopePlugin):
    def activate(self, ctx):
        ctx.register_service("svc.rollback", object(), version="1.0")
        raise RuntimeError("new version activation failed")
"""

LIFO_SOURCE = """
from bandscope.contracts.plugin import BandScopePlugin, Disposable


class _Svc:
    def health_check(self):
        return True

    def ping(self):
        return "ok"


class Plugin(BandScopePlugin):
    def __init__(self):
        self.released = []
        self.deactivate_calls = 0

    def activate(self, ctx):
        self.ctx = ctx
        ctx.track(Disposable(lambda: self.released.append("first"), label="first"))
        ctx.register_service("svc.lifo", _Svc(), version="1.0")
        ctx.contribute("ext.lifo", {"item": 1})
        ctx.subscribe("topic.lifo", lambda payload: None)
        ctx.track(Disposable(lambda: self.released.append("last"), label="last"))

    def deactivate(self):
        self.deactivate_calls += 1
"""

FAIL_PLUGIN_SOURCE = """
from bandscope.contracts.plugin import BandScopePlugin


class Plugin(BandScopePlugin):
    def activate(self, ctx):
        ctx.register_service("svc.fail", object(), version="1.0")
        ctx.contribute("ext.test", "fail-item")
        ctx.subscribe("topic.test", lambda payload: None)
        raise RuntimeError("activation boom")
"""

OK_PLUGIN_SOURCE = """
from bandscope.contracts.plugin import BandScopePlugin


class _Svc:
    def health_check(self):
        return True

    def describe(self):
        return "ok"


class Plugin(BandScopePlugin):
    def activate(self, ctx):
        self.ctx = ctx
        ctx.register_service("svc.ok", _Svc(), version="1.0")
        ctx.contribute("ext.test", "ok-item")
        ctx.subscribe("topic.test", lambda payload: None)
"""


def _discovered(directory: Path) -> discovery.DiscoveredPlugin:
    loaded = manifest.load_manifest_dir(directory, origin=PluginOrigin.LOCAL_UNSIGNED)
    assert loaded.ok and loaded.manifest is not None, loaded.message
    return discovery.DiscoveredPlugin(manifest=loaded.manifest, directory=directory, origin=PluginOrigin.LOCAL_UNSIGNED)


class DagResolutionTests(unittest.TestCase):
    def test_topological_order_and_determinism(self):
        b = manifest_for("b_provider", provides=[ext_decl("svc.b")])
        a = manifest_for(
            "a_mid",
            provides=[ext_decl("svc.a")],
            consumes=[consume_decl("svc.b", ">=1.0", False)],
        )
        c = manifest_for("c_consumer", consumes=[consume_decl("svc.a", ">=1.0", False)])
        d = manifest_for("d_independent")
        plan = resolve_activation_order([c, a, b, d])
        self.assertTrue(plan.ok, plan.message)
        self.assertEqual(plan.order, ("b_provider", "a_mid", "c_consumer", "d_independent"))

    def test_missing_dependency_diagnostic(self):
        manifest = manifest_for("lonely", consumes=[consume_decl("svc.missing", ">=1.0", False)])
        plan = resolve_activation_order([manifest])
        self.assertFalse(plan.ok)
        self.assertEqual(plan.code, ErrorCode.MISSING_DEPENDENCY.value)
        self.assertIn("svc.missing", plan.message)
        self.assertIn("lonely", plan.blame)
        self.assertEqual(plan.missing, (("lonely", "svc.missing"),))
        optional = manifest_for("tolerant", consumes=[consume_decl("svc.missing", ">=1.0", True)])
        self.assertTrue(resolve_activation_order([optional]).ok)

    def test_cyclic_dependency_diagnostic(self):
        a = manifest_for(
            "cycle_a",
            provides=[ext_decl("svc.cycle.a")],
            consumes=[consume_decl("svc.cycle.b", ">=1.0", False)],
        )
        b = manifest_for(
            "cycle_b",
            provides=[ext_decl("svc.cycle.b")],
            consumes=[consume_decl("svc.cycle.a", ">=1.0", False)],
        )
        plan = resolve_activation_order([a, b])
        self.assertFalse(plan.ok)
        self.assertEqual(plan.code, ErrorCode.CYCLIC_DEPENDENCY.value)
        self.assertIn("循环依赖", plan.message)
        self.assertTrue(plan.cycles)
        self.assertIn("cycle_a", plan.blame)
        self.assertIn("cycle_b", plan.blame)

    def test_self_dependency_is_cycle(self):
        a = manifest_for(
            "selfie",
            provides=[ext_decl("svc.self")],
            consumes=[consume_decl("svc.self", ">=1.0", False)],
        )
        plan = resolve_activation_order([a])
        self.assertFalse(plan.ok)
        self.assertEqual(plan.code, ErrorCode.CYCLIC_DEPENDENCY.value)

    def test_service_provider_conflict_diagnostic(self):
        a = manifest_for("p_a", provides=[ext_decl("svc.dup")])
        b = manifest_for("p_b", provides=[ext_decl("svc.dup")])
        plan = resolve_activation_order([a, b])
        self.assertFalse(plan.ok)
        self.assertEqual(plan.code, ErrorCode.PROVIDER_CONFLICT.value)
        self.assertTrue(plan.conflicts)

    def test_chosen_core_provider_filters_alternates_and_orders_consumers(self):
        default_provider = manifest_for(
            "builtin.canvas_default", provides=[core_decl("core.canvas")], origin=PluginOrigin.BUNDLED
        )
        alt_provider = manifest_for("alt.canvas", provides=[core_decl("core.canvas")])
        consumer = manifest_for("consumer", consumes=[consume_decl("core.canvas", ">=2.0,<3.0")])
        chosen = {"core.canvas": "alt.canvas"}
        selected = select_active_manifests([default_provider, alt_provider, consumer], chosen_core_providers=chosen)
        self.assertEqual(sorted(selected), ["alt.canvas", "consumer"])
        plan = resolve_activation_order([default_provider, alt_provider, consumer], chosen_core_providers=chosen)
        self.assertTrue(plan.ok, plan.message)
        self.assertEqual(plan.order, ("alt.canvas", "consumer"))


class KernelLifecycleTests(unittest.TestCase):
    def test_partial_activation_failure_rolls_back_atomically(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "plugins"
            ok_dir = write_plugin(root, "p_a_ok", entry_source=OK_PLUGIN_SOURCE)
            fail_dir = write_plugin(root, "p_b_fail", entry_source=FAIL_PLUGIN_SOURCE)
            kernel = KernelRuntime(data_root=Path(tmp) / "data")
            try:
                result = kernel.activate_discovered_batch([_discovered(ok_dir), _discovered(fail_dir)])
                self.assertFalse(result.ok)
                self.assertEqual(result.code, ErrorCode.ACTIVATION_FAILED.value)
                self.assertEqual(result.failed_plugin_id, "p_b_fail")
                self.assertEqual(result.rolled_back, ("p_a_ok",))
                self.assertEqual(kernel.services.service_ids(), ())
                self.assertEqual(kernel.extensions.all_records(), ())
                self.assertEqual(kernel.events.subscriber_count(), 0)
                self.assertEqual(kernel.active_instances(), ())
            finally:
                kernel.shutdown()

    def test_batch_without_rollback_keeps_successful_plugins(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "plugins"
            ok_dir = write_plugin(root, "p_a_ok", entry_source=OK_PLUGIN_SOURCE)
            fail_dir = write_plugin(root, "p_b_fail", entry_source=FAIL_PLUGIN_SOURCE)
            kernel = KernelRuntime(data_root=Path(tmp) / "data")
            try:
                result = kernel.activate_discovered_batch(
                    [_discovered(ok_dir), _discovered(fail_dir)], rollback_on_failure=False
                )
                self.assertFalse(result.ok)
                self.assertEqual(result.activated, ("p_a_ok",))
                self.assertEqual(result.failed_plugin_id, "p_b_fail")
                self.assertIsNotNone(kernel.active_instance("p_a_ok"))
                self.assertEqual(kernel.services.service_ids(), ("svc.ok",))
            finally:
                kernel.shutdown()

    def test_deactivation_is_lifo_idempotent_and_seals_handles(self):
        with tempfile.TemporaryDirectory() as tmp:
            kernel = KernelRuntime(data_root=Path(tmp) / "data")
            ns = {"BandScopePlugin": BandScopePlugin, "Disposable": Disposable}
            exec(
                "\n".join(line for line in LIFO_SOURCE.splitlines() if not line.startswith("from ")),
                ns,
            )
            plugin = ns["Plugin"]()
            instance = kernel.activate_plugin_object(plugin, plugin_id="p.lifo")
            handle = instance.context.get_service("svc.lifo")
            self.assertEqual(handle.ping(), "ok")
            contributions = instance.context.contributions("ext.lifo")
            self.assertEqual(len(contributions), 1)
            instance.deactivate()
            instance.deactivate()
            self.assertEqual(plugin.deactivate_calls, 1)
            self.assertEqual(plugin.released, ["last", "first"])
            self.assertFalse(instance.active)
            with self.assertRaises(StalePluginInstanceError):
                handle.ping()
            with self.assertRaises(StalePluginInstanceError):
                instance.context.contributions("ext.lifo")
            with self.assertRaises(StalePluginInstanceError):
                instance.context.get_service("svc.lifo")
            with self.assertRaises(StalePluginInstanceError):
                instance.context.publish("topic.lifo", {})
            self.assertEqual(kernel.services.service_ids(), ())
            self.assertEqual(kernel.extensions.all_records(), ())
            self.assertEqual(kernel.events.subscriber_count(), 0)
            kernel.shutdown()

    def test_stale_service_proxy_after_consumer_deactivation(self):
        with tempfile.TemporaryDirectory() as tmp:
            kernel = KernelRuntime(data_root=Path(tmp) / "data")
            provider_dir = write_plugin(
                Path(tmp) / "plugins", "p_provider", provides=["svc.target"]
            )
            provider_instance = kernel.activate_manifest(_discovered(provider_dir).manifest, provider_dir)
            consumer_ns = {}
            consumer_source = (
                "class Plugin:\n"
                "    def activate(self, ctx):\n"
                "        self.handle = ctx.get_service('svc.target')\n"
                "    def deactivate(self):\n"
                "        pass\n"
            )
            exec(consumer_source, {}, consumer_ns)
            consumer = consumer_ns["Plugin"]()
            consumer_instance = kernel.activate_plugin_object(consumer, plugin_id="p_consumer")
            self.assertEqual(consumer.handle.ping(), "pong:p_provider")
            consumer_instance.deactivate()
            with self.assertRaises(StalePluginInstanceError):
                consumer.handle.ping()
            self.assertTrue(provider_instance.active)
            kernel.shutdown()
            self.assertFalse(provider_instance.active)

    def test_hot_reload_restores_state_and_seals_old_instance(self):
        with tempfile.TemporaryDirectory() as tmp:
            plugin_dir = write_plugin(Path(tmp) / "plugins", "p.reload", entry_source=STATE_PLUGIN_SOURCE)
            kernel = KernelRuntime(data_root=Path(tmp) / "data")
            try:
                instance = kernel.activate_manifest(_discovered(plugin_dir).manifest, plugin_dir)
                old_handle = instance.context.get_service("svc.state")
                old_handle.set(42)
                self.assertEqual(old_handle.get(), 42)
                receipt = kernel.reload_plugin("p.reload")
                self.assertTrue(receipt.ok, receipt.message)
                self.assertTrue(receipt.state_restored)
                self.assertFalse(receipt.rolled_back)
                self.assertNotEqual(receipt.old_instance_token, receipt.new_instance_token)
                new_instance = kernel.active_instance("p.reload")
                self.assertIsNotNone(new_instance)
                self.assertIsNot(new_instance, instance)
                self.assertFalse(instance.active)
                self.assertEqual(kernel.services.lookup("svc.state").get(), 42)
                with self.assertRaises(StalePluginInstanceError):
                    old_handle.get()
            finally:
                kernel.shutdown()

    def test_hot_reload_restore_failure_degrades_to_clean_default(self):
        with tempfile.TemporaryDirectory() as tmp:
            plugin_dir = write_plugin(Path(tmp) / "plugins", "p.badrestore", entry_source=RESTORE_FAIL_SOURCE)
            kernel = KernelRuntime(data_root=Path(tmp) / "data")
            try:
                instance = kernel.activate_manifest(_discovered(plugin_dir).manifest, plugin_dir)
                kernel.services.lookup("svc.state").set(99)
                receipt = kernel.reload_plugin("p.badrestore")
                self.assertTrue(receipt.ok, receipt.message)
                self.assertFalse(receipt.state_restored)
                self.assertIn("restore_state", receipt.state_migration_warning)
                self.assertFalse(instance.active)
                self.assertEqual(kernel.services.lookup("svc.state").get(), 0)
            finally:
                kernel.shutdown()

    def test_hot_reload_invalid_export_state_is_warned_and_rebuilt(self):
        with tempfile.TemporaryDirectory() as tmp:
            plugin_dir = write_plugin(Path(tmp) / "plugins", "p.badstate", entry_source=INVALID_STATE_SOURCE)
            kernel = KernelRuntime(data_root=Path(tmp) / "data")
            try:
                kernel.activate_manifest(_discovered(plugin_dir).manifest, plugin_dir)
                kernel.services.lookup("svc.state").set(7)
                receipt = kernel.reload_plugin("p.badstate")
                self.assertTrue(receipt.ok, receipt.message)
                self.assertFalse(receipt.state_restored)
                self.assertIn("schema_version", receipt.state_migration_warning)
                self.assertEqual(kernel.services.lookup("svc.state").get(), 0)
            finally:
                kernel.shutdown()

    def test_hot_reload_activation_failure_rolls_back_previous_version(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "plugins"
            good_dir = write_plugin(root, "p.rollback", directory="good", provides=["svc.rollback"], entry_source=GOOD_ROLLBACK_SOURCE)
            bad_dir = write_plugin(root, "p.rollback", directory="bad", provides=["svc.rollback"], entry_source=BAD_ROLLBACK_SOURCE)
            kernel = KernelRuntime(data_root=Path(tmp) / "data")
            try:
                good_instance = kernel.activate_manifest(_discovered(good_dir).manifest, good_dir)
                self.assertEqual(kernel.services.lookup("svc.rollback").marker(), "good")
                bad_manifest = _discovered(bad_dir).manifest
                receipt = kernel.reload_plugin("p.rollback", manifest=bad_manifest, directory=bad_dir)
                self.assertFalse(receipt.ok)
                self.assertEqual(receipt.code, ErrorCode.RELOAD_ROLLED_BACK.value)
                self.assertTrue(receipt.rolled_back)
                self.assertIn("上一版本", receipt.message)
                active = kernel.active_instance("p.rollback")
                self.assertIsNotNone(active)
                self.assertIsNot(active, good_instance)
                self.assertFalse(good_instance.active)
                self.assertEqual(kernel.services.lookup("svc.rollback").marker(), "good")
            finally:
                kernel.shutdown()

    def test_deactivating_instance_proxy_call_raises_stale(self):
        class _Svc:
            def health_check(self):
                return True
            def ping(self):
                return "ok"

        class _Provider(BandScopePlugin):
            def activate(self, ctx):
                ctx.register_service("svc.deact", _Svc(), version="1.0")

        class _Consumer(BandScopePlugin):
            def __init__(self):
                self.observed = []

            def activate(self, ctx):
                self.proxy = ctx.get_service("svc.deact")

            def deactivate(self):
                try:
                    self.proxy.ping()
                    self.observed.append("called")
                except StalePluginInstanceError:
                    self.observed.append("stale")

        with tempfile.TemporaryDirectory() as tmp:
            kernel = KernelRuntime(data_root=Path(tmp) / "data")
            kernel.activate_plugin_object(_Provider(), plugin_id="p.provider")
            consumer = _Consumer()
            instance = kernel.activate_plugin_object(consumer, plugin_id="p.consumer")
            self.assertEqual(consumer.proxy.ping(), "ok")
            instance.deactivate()
            self.assertEqual(consumer.observed, ["stale"])
            with self.assertRaises(StalePluginInstanceError):
                consumer.proxy.ping()
            kernel.shutdown()

    def test_service_proxy_wraps_attributes_and_injects_caller_context(self):
        from bandscope.kernel.caller import current_caller_plugin_id

        class _Nested:
            def who(self):
                return current_caller_plugin_id()

        class _Service:
            def __init__(self):
                self.nested = _Nested()
                self.label = "hello"
                self._secret = "hidden"

            @property
            def observed_caller(self):
                return current_caller_plugin_id()

            def health_check(self):
                return True

            def who(self):
                return current_caller_plugin_id()

        class _Provider(BandScopePlugin):
            def activate(self, ctx):
                ctx.register_service("svc.attrs", _Service(), version="1.0")

        class _Consumer(BandScopePlugin):
            def activate(self, ctx):
                self.proxy = ctx.get_service("svc.attrs")

        with tempfile.TemporaryDirectory() as tmp:
            kernel = KernelRuntime(data_root=Path(tmp) / "data")
            kernel.activate_plugin_object(_Provider(), plugin_id="p.attrs")
            consumer = _Consumer()
            consumer_instance = kernel.activate_plugin_object(
                consumer, plugin_id="p.attrs.consumer"
            )
            self.assertIsNone(current_caller_plugin_id())
            self.assertEqual(consumer.proxy.who(), "p.attrs.consumer")
            self.assertIsNone(current_caller_plugin_id())
            raw_nested = kernel.services.lookup("svc.attrs").nested
            wrapped = consumer.proxy.nested
            self.assertIsNot(wrapped, raw_nested)
            self.assertEqual(wrapped.who(), "p.attrs.consumer")
            self.assertEqual(consumer.proxy.label, "hello")
            self.assertEqual(str(consumer.proxy.label), "hello")
            self.assertEqual(consumer.proxy.observed_caller, "p.attrs.consumer")
            with self.assertRaises(AttributeError):
                getattr(consumer.proxy, "_secret")
            consumer_instance.deactivate()
            with self.assertRaises(StalePluginInstanceError):
                consumer.proxy.nested.who()
            with self.assertRaises(StalePluginInstanceError):
                consumer.proxy.label
            kernel.shutdown()

    def test_sealed_proxies_and_settings_store_have_no_private_state(self):
        class _Nested:
            def __init__(self):
                self.label = "nested"

            def who(self):
                return "nested"

        class _Service:
            def __init__(self):
                self.nested = _Nested()
                self.value = 3

            def health_check(self):
                return True

            def ping(self):
                return "ok"

        class _DeniedService:
            def health_check(self):
                return True

            def secret(self):
                return "raw"

        class _NestedDenied:
            def who(self):
                return "raw"

        class _DeniedNestedService(_DeniedService):
            def __init__(self):
                self.nested = _NestedDenied()

        class _Provider(BandScopePlugin):
            def activate(self, ctx):
                ctx.register_service("svc.sealed", _Service(), version="1.0")
                ctx.register_service("svc.denied", _DeniedNestedService(), version="1.0")

        class _Consumer(BandScopePlugin):
            def activate(self, ctx):
                self.context = ctx
                self.proxy = ctx.get_service("svc.sealed")
                self.denied = ctx.get_service("svc.denied")
                self.store = ctx.settings_store()

        with tempfile.TemporaryDirectory() as tmp:
            kernel = KernelRuntime(data_root=Path(tmp) / "data")
            kernel.activate_plugin_object(_Provider(), plugin_id="p.sealed.provider")
            kernel.services.set_call_authorizer(
                "svc.denied",
                lambda caller, name, args, kwargs: (
                    False,
                    {"ok": False, "code": "not_authorized", "message": "denied"},
                ),
            )
            consumer = _Consumer()
            instance = kernel.activate_plugin_object(
                consumer, plugin_id="p.sealed.consumer"
            )
            self.assertEqual(self.proxy_slots(consumer.proxy), ())
            attr_proxy = consumer.proxy.nested
            denied_proxy = consumer.denied.secret
            chained_denied = consumer.denied.nested.who
            store_proxy = consumer.store
            for obj in (
                consumer.proxy,
                attr_proxy,
                consumer.proxy.value,
                consumer.denied,
                denied_proxy,
                chained_denied,
                store_proxy,
            ):
                self.assertEqual(type(obj).__slots__, ())
                self.assertFalse(hasattr(obj, "__dict__"))
                for attr in (
                    "_registry",
                    "_caller",
                    "_service_id",
                    "_root",
                    "_path",
                    "_name",
                    "_values",
                    "_lock",
                    "_instance",
                    "__dict__",
                ):
                    with self.assertRaises(AttributeError):
                        getattr(obj, attr)
            with self.assertRaises(AttributeError):
                getattr(consumer.context, "_instance")
            self.assertEqual(consumer.proxy.ping(), "ok")
            self.assertEqual(consumer.proxy.nested.who(), "nested")
            self.assertEqual(str(consumer.proxy.value), "3")
            self.assertEqual(str(attr_proxy.label), "nested")
            self.assertEqual(consumer.denied.secret(), {
                "ok": False,
                "code": "not_authorized",
                "message": "denied",
            })
            self.assertEqual(consumer.denied.nested.who(), {
                "ok": False,
                "code": "not_authorized",
                "message": "denied",
            })
            self.assertEqual(store_proxy.plugin_id, "p.sealed.consumer")
            store_proxy.set("k", "v1")
            self.assertEqual(store_proxy.get("k"), "v1")
            self.assertEqual(dict(store_proxy.all()), {"k": "v1"})
            store_proxy.delete("k")
            self.assertIsNone(store_proxy.get("k"))

            instance.deactivate()
            for stale_call in (
                lambda: consumer.proxy.ping(),
                lambda: consumer.proxy.nested.who(),
                lambda: consumer.proxy.value,
                lambda: consumer.proxy.nested.label,
                lambda: consumer.denied.secret(),
                lambda: consumer.denied.nested.who(),
                lambda: consumer.context.settings_store(),
                lambda: consumer.store.get("k"),
                lambda: consumer.store.set("k", "v2"),
                lambda: consumer.store.all(),
                lambda: consumer.store.clear(),
            ):
                with self.assertRaises(StalePluginInstanceError):
                    stale_call()
            kernel.shutdown()

    @staticmethod
    def proxy_slots(proxy):
        return type(proxy).__slots__

if __name__ == "__main__":
    unittest.main()
