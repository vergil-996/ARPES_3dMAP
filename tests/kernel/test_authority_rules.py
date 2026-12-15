# -*- coding: utf-8 -*-
"""Merge Gate 1 第六轮：默认拒绝授权边界的内核级回归（合成插件、临时目录）。"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from bandscope.contracts.errors import NotAuthorizedError, StalePluginInstanceError
from bandscope.contracts.plugin import BandScopePlugin
from bandscope.contracts.services import (
    CORE_CANVAS,
    CORE_DATA,
    CORE_WORKSPACE,
)
from bandscope.kernel.caller import caller_scope
from bandscope.kernel.lifecycle import KernelRuntime


class _WorkspaceService:
    def __init__(self, tag: str) -> None:
        self.tag = tag

    def health_check(self) -> bool:
        return True

    def custom_marker(self) -> str:
        return f"custom:{self.tag}"


class _CanvasService:
    def __init__(self) -> None:
        self.attached = []

    def health_check(self) -> bool:
        return True

    def attach_view(self, view_id, page, parent_widget=None):
        self.attached.append(view_id)
        return {"view_id": view_id}

    def detach_view(self, view_id, *, reason=""):
        if view_id in self.attached:
            self.attached.remove(view_id)

    def custom_marker(self) -> str:
        return "canvas-custom"


class _PublishingProvider(BandScopePlugin):
    def __init__(self, service_id: str, tag: str) -> None:
        self.service_id = service_id
        self.tag = tag
        self.ctx = None
        self.proxy = None
        self.received = []

    def activate(self, ctx) -> None:
        self.ctx = ctx
        ctx.register_service(self.service_id, _WorkspaceService(self.tag), version="2.0")
        self.proxy = ctx.get_service(self.service_id)
        ctx.subscribe("workspace.service_event", self.received.append)
        ctx.subscribe(f"probe.{self.tag}.custom", self.received.append)

    def publish(self, topic, payload) -> None:
        self.ctx.publish(topic, payload)


class _ConsumerPlugin(BandScopePlugin):
    def __init__(self) -> None:
        self.ctx = None
        self.workspace_proxy = None

    def activate(self, ctx) -> None:
        self.ctx = ctx
        self.workspace_proxy = ctx.get_service(CORE_WORKSPACE)

    def publish(self, topic, payload) -> None:
        self.ctx.publish(topic, payload)


class PublishAuthorityTests(unittest.TestCase):
    def test_publish_namespace_is_dynamic_default_deny_and_uses_own_namespace(self):
        with tempfile.TemporaryDirectory() as tmp:
            kernel = KernelRuntime(data_root=Path(tmp) / "data")
            try:
                provider = _PublishingProvider(CORE_WORKSPACE, "workspace_provider")
                kernel.activate_plugin_object(
                    provider, plugin_id="probe.workspace_provider"
                )
                consumer = _ConsumerPlugin()
                kernel.activate_plugin_object(consumer, plugin_id="probe.consumer")

                # 当前 core.workspace 提供者：可发布自己服务命名空间与自有命名空间。
                provider.publish("workspace.service_event", {"n": 1})
                provider.publish("probe.workspace_provider.custom", {"n": 2})
                self.assertEqual(
                    [dict(item) for item in provider.received],
                    [{"n": 1}, {"n": 2}],
                )
                # 该提供者不是 core.data 提供者、也不能伪造内核/其他命名空间。
                for topic in (
                    "data.source_unloaded",
                    "data.source_loaded",
                    "shell.theme_changed",
                    "canvas.volume_loaded",
                    "kernel.plugin_deactivated",
                    "other.plugin.event",
                ):
                    with self.subTest(topic=topic):
                        with self.assertRaises(NotAuthorizedError):
                            provider.publish(topic, {"forged": True})

                # 外部消费插件只能发布自身命名空间。
                consumer.publish("probe.consumer.custom", {"ok": True})
                for topic in (
                    "workspace.service_event",
                    "data.source_unloaded",
                    "kernel.plugin_activated",
                ):
                    with self.subTest(consumer_topic=topic):
                        with self.assertRaises(NotAuthorizedError):
                            consumer.publish(topic, {"forged": True})

                # 服务代理：提供者自身可调用非契约方法，非提供者仅可调契约方法。
                self.assertEqual(provider.proxy.custom_marker(), "custom:workspace_provider")
                self.assertTrue(provider.proxy.health_check())
                self.assertTrue(consumer.workspace_proxy.health_check())
                denied = consumer.workspace_proxy.custom_marker()
                self.assertFalse(denied.ok)
                self.assertEqual(denied.code, "not_authorized")

                # 替换提供者后，归属按注册表当前提供者动态判定。
                self.assertTrue(kernel.deactivate_plugin("probe.workspace_provider"))
                with self.assertRaises(StalePluginInstanceError):
                    provider.proxy.custom_marker()
                replacement = _PublishingProvider(CORE_WORKSPACE, "replacement")
                kernel.activate_plugin_object(
                    replacement, plugin_id="probe.workspace_replacement"
                )
                self.assertEqual(replacement.proxy.custom_marker(), "custom:replacement")
                replacement.publish("workspace.service_event", {"n": 3})
                self.assertEqual(replacement.received[-1].get("n"), 3)
                with self.assertRaises(StalePluginInstanceError):
                    provider.publish("workspace.service_event", {"n": 4})
                # 已缓存代理动态绑定新提供者；非契约方法仍被拒绝。
                self.assertTrue(consumer.workspace_proxy.health_check())
                denied_after = consumer.workspace_proxy.custom_marker()
                self.assertEqual(denied_after.code, "not_authorized")
            finally:
                kernel.shutdown()


class _CanvasProviderPlugin(BandScopePlugin):
    def __init__(self) -> None:
        self.ctx = None
        self.proxy = None

    def activate(self, ctx) -> None:
        self.ctx = ctx
        ctx.register_service(CORE_CANVAS, _CanvasService(), version="2.0")
        self.proxy = ctx.get_service(CORE_CANVAS)


class _WorkspaceProviderPlugin(BandScopePlugin):
    def __init__(self) -> None:
        self.ctx = None
        self.canvas = None
        self.owners = None
        self.item = None
        self.contribution_context = None
        self.contribution_owner = None

    def activate(self, ctx) -> None:
        self.ctx = ctx
        ctx.register_service(CORE_WORKSPACE, _WorkspaceService("external"), version="2.0")
        self.canvas = ctx.get_service(CORE_CANVAS)
        self.owners = ctx.get_service("kernel.extension_owners")
        self.item = {"probe": "owner"}
        ctx.contribute("ext.owner.probe", self.item)

    def probe(self) -> None:
        self.canvas.attach_view("v-ext", {"page": 1}, None)
        self.canvas.detach_view("v-ext", reason="done")
        self.contribution_owner = self.owners.contribution_owner(
            "ext.owner.probe", self.item
        )
        self.contribution_context = self.owners.contribution_context(
            "ext.owner.probe", self.item
        )

    def publish(self, topic, payload) -> None:
        self.ctx.publish(topic, payload)


class _OtherConsumerPlugin(BandScopePlugin):
    def __init__(self) -> None:
        self.ctx = None
        self.canvas = None
        self.workspace = None
        self.owners = None

    def activate(self, ctx) -> None:
        self.ctx = ctx
        self.canvas = ctx.get_service(CORE_CANVAS)
        self.workspace = ctx.get_service(CORE_WORKSPACE)
        self.owners = ctx.get_service("kernel.extension_owners")

    def publish(self, topic, payload) -> None:
        self.ctx.publish(topic, payload)


class DynamicOwnershipTests(unittest.TestCase):
    def test_dynamic_provider_events_non_contract_calls_and_contribution_context(self):
        with tempfile.TemporaryDirectory() as tmp:
            kernel = KernelRuntime(data_root=Path(tmp) / "data")
            try:
                kernel._register_kernel_services()
                canvas_plugin = _CanvasProviderPlugin()
                kernel.activate_plugin_object(
                    canvas_plugin, plugin_id="probe.canvas_provider"
                )
                workspace_plugin = _WorkspaceProviderPlugin()
                workspace_instance = kernel.activate_plugin_object(
                    workspace_plugin, plugin_id="probe.workspace_provider"
                )
                consumer = _OtherConsumerPlugin()
                kernel.activate_plugin_object(consumer, plugin_id="probe.consumer")

                # 外部替代 core.workspace 提供者：可 attach/detach、查询贡献方上下文、
                # 调用自身非契约方法、发布自己服务命名空间事件。
                workspace_plugin.probe()
                self.assertEqual(workspace_plugin.contribution_owner, "probe.workspace_provider")
                self.assertIs(
                    workspace_plugin.contribution_context, workspace_instance.context
                )
                self.assertEqual(
                    kernel.services.lookup(CORE_CANVAS).attached, []
                )
                workspace_plugin.publish("workspace.external_event", {"ok": True})

                # 动态判定而非写死 builtin.*：没有 builtin.workspace 提供者时被拒绝。
                owners = kernel.services.lookup("kernel.extension_owners")
                with caller_scope("probe.workspace_provider"):
                    self.assertEqual(
                        owners.contribution_owner("ext.owner.probe", workspace_plugin.item),
                        "probe.workspace_provider",
                    )
                for fake_builtin in ("builtin.workspace", "builtin.canvas", "builtin.shell"):
                    with self.subTest(fake_builtin=fake_builtin):
                        with caller_scope(fake_builtin):
                            with self.assertRaises(NotAuthorizedError):
                                owners.contribution_owner(
                                    "ext.owner.probe", workspace_plugin.item
                                )

                # 非提供者：核心服务仅契约方法可用；挂载/卸载与归属查询被拒。
                self.assertTrue(consumer.workspace.health_check())
                denied_marker = consumer.workspace.custom_marker()
                self.assertEqual(denied_marker.code, "not_authorized")
                self.assertTrue(consumer.canvas.health_check())
                for name, call in (
                    ("attach_view", lambda: consumer.canvas.attach_view("v-x", {}, None)),
                    ("detach_view", lambda: consumer.canvas.detach_view("v-x")),
                    ("custom_marker", lambda: consumer.canvas.custom_marker()),
                ):
                    with self.subTest(method=name):
                        denied = call()
                        self.assertFalse(denied.ok)
                        self.assertEqual(denied.code, "not_authorized")
                denied_owner = consumer.owners.contribution_owner(
                    "ext.owner.probe", workspace_plugin.item
                )
                self.assertEqual(denied_owner.code, "not_authorized")
                with self.assertRaises(NotAuthorizedError):
                    consumer.publish("workspace.external_event", {"forged": True})

                # 画布提供者自身经服务代理调用 attach_view 也必须让位于工作区提供者。
                denied_canvas_self = canvas_plugin.proxy.attach_view("v-self", {}, None)
                self.assertEqual(denied_canvas_self.code, "not_authorized")
            finally:
                kernel.shutdown()


if __name__ == "__main__":
    unittest.main()
