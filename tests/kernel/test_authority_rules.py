# -*- coding: utf-8 -*-
"""Merge Gate 1 第六轮：默认拒绝授权边界的内核级回归（合成插件、临时目录）。"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from bandscope.contracts.errors import NotAuthorizedError, StalePluginInstanceError
from bandscope.contracts.plugin import BandScopePlugin
from bandscope.contracts.services import (
    CORE_CANVAS,
    CORE_DATA,
    CORE_SHELL,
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


class _CrossDataService:
    """真实内核授权回归用 core.data 提供者替身。"""

    def __init__(self) -> None:
        self.sources = [{"source_id": "src-1"}]
        self.unloaded = []

    def health_check(self) -> bool:
        return True

    def list_sources(self):
        return tuple(dict(item) for item in self.sources)

    def unload_source(self, source_id):
        self.unloaded.append(str(source_id))
        self.sources = [item for item in self.sources if item["source_id"] != str(source_id)]
        return SimpleNamespace(ok=True, code="ok", message="", source_id=str(source_id))


class _CrossCanvasService:
    def __init__(self) -> None:
        self.attached = []
        self.subscriptions = []
        self.point_limits = {}

    def health_check(self) -> bool:
        return True

    def attach_view(self, view_id, page, parent_widget=None):
        self.attached.append(str(view_id))
        return {"view_id": str(view_id)}

    def detach_view(self, view_id, *, reason=""):
        if view_id in self.attached:
            self.attached.remove(view_id)

    def subscribe_refresh_status(self, view_id, on_status, on_failed=None):
        record = {
            "view_id": str(view_id),
            "on_status": on_status,
            "on_failed": on_failed,
            "released": False,
        }
        self.subscriptions.append(record)
        return SimpleNamespace(release=lambda: record.__setitem__("released", True))

    def set_volume_event_point_limit(self, plugin_id, count):
        self.point_limits[str(plugin_id)] = None if count is None else int(count)

    def clear_volume_event_point_limit(self, plugin_id):
        self.point_limits.pop(str(plugin_id), None)


class _CrossWorkspaceService:
    def __init__(self) -> None:
        self.reorder_calls = []

    def health_check(self) -> bool:
        return True

    def reorder_page(self, dragged_page_id, reference_page_id, *, before=True):
        self.reorder_calls.append((str(dragged_page_id), str(reference_page_id), bool(before)))
        return SimpleNamespace(ok=True, code="ok", message="reordered")


class _CrossShellService:
    def __init__(self) -> None:
        self.refresh_calls = 0
        self.menu_calls = []

    def health_check(self) -> bool:
        return True

    def refresh_slots(self) -> None:
        self.refresh_calls += 1

    def build_context_menu(self, slot_id, parent=None):
        self.menu_calls.append((str(slot_id), parent))
        return {"slot_id": str(slot_id)}

    def show_toast(self, level, message, **_kwargs) -> None:
        pass

    def execute_command(self, command_id, **kwargs):
        return SimpleNamespace(ok=True, code="ok", message="", result=None)


class _RolePlugin(BandScopePlugin):
    """可注册指定核心服务并经真实服务代理调用其他服务的插件。"""

    def __init__(self) -> None:
        self.ctx = None

    def activate(self, ctx) -> None:
        self.ctx = ctx

    def provide(self, service_id, impl) -> None:
        self.ctx.register_service(service_id, impl, version="2.0")

    def call(self, service_id, method, *args, **kwargs):
        proxy = self.ctx.get_service(service_id, required=False)
        return getattr(proxy, method)(*args, **kwargs)


class CrossPluginContractAuthorizationTests(unittest.TestCase):
    """使用真实 KernelRuntime 授权器验证跨插件调用放行与特权方法拒绝。"""

    def test_cross_plugin_contract_calls_succeed_and_privileged_members_are_denied(self):
        with tempfile.TemporaryDirectory() as tmp:
            kernel = KernelRuntime(data_root=Path(tmp) / "data")
            try:
                kernel._register_kernel_services()
                data_impl = _CrossDataService()
                canvas_impl = _CrossCanvasService()
                workspace_impl = _CrossWorkspaceService()
                shell_impl = _CrossShellService()

                workspace_plugin = _RolePlugin()
                kernel.activate_plugin_object(workspace_plugin, plugin_id="probe.workspace")
                shell_plugin = _RolePlugin()
                kernel.activate_plugin_object(shell_plugin, plugin_id="probe.shell")
                plugin_voxel = _RolePlugin()
                kernel.activate_plugin_object(plugin_voxel, plugin_id="probe.voxel")
                unrelated = _RolePlugin()
                kernel.activate_plugin_object(unrelated, plugin_id="probe.unrelated")
                data_plugin = _RolePlugin()
                kernel.activate_plugin_object(data_plugin, plugin_id="probe.data")
                canvas_plugin = _RolePlugin()
                kernel.activate_plugin_object(canvas_plugin, plugin_id="probe.canvas")

                data_plugin.provide(CORE_DATA, data_impl)
                canvas_plugin.provide(CORE_CANVAS, canvas_impl)
                shell_plugin.provide(CORE_SHELL, shell_impl)
                workspace_plugin.provide(CORE_WORKSPACE, workspace_impl)

                # workspace -> data：list_sources / unload_source（工作区关闭根页路径）。
                self.assertEqual(
                    tuple(workspace_plugin.call(CORE_DATA, "list_sources")),
                    ({"source_id": "src-1"},),
                )
                unloaded = workspace_plugin.call(CORE_DATA, "unload_source", "src-1")
                self.assertTrue(unloaded.ok, getattr(unloaded, "message", unloaded))
                self.assertEqual(data_impl.unloaded, ["src-1"])

                # shell -> workspace：reorder_page（页序持久化恢复路径）。
                reordered = shell_plugin.call(
                    CORE_WORKSPACE, "reorder_page", "p1", "p2", before=True
                )
                self.assertTrue(reordered.ok, getattr(reordered, "message", reordered))
                self.assertEqual(workspace_impl.reorder_calls, [("p1", "p2", True)])

                # shell -> canvas：订阅刷新状态（状态栏阶段监视路径）。
                statuses = []
                failures = []
                handle = shell_plugin.call(
                    CORE_CANVAS,
                    "subscribe_refresh_status",
                    "v1",
                    lambda phase, backend: statuses.append((phase, backend)),
                    lambda request, message: failures.append((request, message)),
                )
                self.assertIsNotNone(handle)
                self.assertEqual(len(canvas_impl.subscriptions), 1)
                subscription = canvas_impl.subscriptions[0]
                self.assertEqual(subscription["view_id"], "v1")
                subscription["on_status"]("complete", "CPU")
                self.assertEqual(statuses, [("complete", "CPU")])
                handle.release()
                self.assertTrue(subscription["released"])

                # workspace -> shell：refresh_slots / build_context_menu。
                self.assertIsNone(workspace_plugin.call(CORE_SHELL, "refresh_slots"))
                self.assertEqual(shell_impl.refresh_calls, 1)
                menu = workspace_plugin.call(
                    CORE_SHELL, "build_context_menu", "page_tree.context_menu", None
                )
                self.assertEqual(menu, {"slot_id": "page_tree.context_menu"})
                self.assertEqual(shell_impl.menu_calls, [("page_tree.context_menu", None)])

                # 画布体事件抽样点数：插件仅可为自身登记，冒用他人 plugin_id 被拒。
                plugin_voxel.call(
                    CORE_CANVAS, "set_volume_event_point_limit", "probe.voxel", 12000
                )
                self.assertEqual(canvas_impl.point_limits, {"probe.voxel": 12000})
                spoof = unrelated.call(
                    CORE_CANVAS, "set_volume_event_point_limit", "probe.voxel", 999
                )
                self.assertFalse(bool(spoof))
                self.assertEqual(getattr(spoof, "code", ""), "not_authorized")
                self.assertEqual(canvas_impl.point_limits, {"probe.voxel": 12000})
                plugin_voxel.call(
                    CORE_CANVAS, "clear_volume_event_point_limit", "probe.voxel"
                )
                self.assertEqual(canvas_impl.point_limits, {})

                # 无关插件仍被拒绝调用特权成员，且不改变任何宿主状态。
                snapshot = (
                    list(data_impl.sources),
                    list(data_impl.unloaded),
                    list(workspace_impl.reorder_calls),
                    list(canvas_impl.attached),
                    len(canvas_impl.subscriptions),
                    shell_impl.refresh_calls,
                    list(shell_impl.menu_calls),
                    dict(canvas_impl.point_limits),
                )
                denied_calls = (
                    ("core.data.list_sources", lambda: unrelated.call(CORE_DATA, "list_sources")),
                    (
                        "core.data.unload_source",
                        lambda: unrelated.call(CORE_DATA, "unload_source", "src-1"),
                    ),
                    (
                        "core.workspace.reorder_page",
                        lambda: unrelated.call(CORE_WORKSPACE, "reorder_page", "p1", "p2"),
                    ),
                    (
                        "core.canvas.subscribe_refresh_status",
                        lambda: unrelated.call(
                            CORE_CANVAS, "subscribe_refresh_status", "v1", lambda *_a: None
                        ),
                    ),
                    (
                        "core.canvas.attach_view",
                        lambda: unrelated.call(CORE_CANVAS, "attach_view", "v-x", {}, None),
                    ),
                    (
                        "core.shell.refresh_slots",
                        lambda: unrelated.call(CORE_SHELL, "refresh_slots"),
                    ),
                    (
                        "core.shell.build_context_menu",
                        lambda: unrelated.call(
                            CORE_SHELL, "build_context_menu", "page_tree.context_menu", None
                        ),
                    ),
                )
                for label, call in denied_calls:
                    with self.subTest(label=label):
                        denied = call()
                        self.assertFalse(bool(denied), (label, denied))
                        self.assertEqual(
                            getattr(denied, "code", ""), "not_authorized", (label, denied)
                        )
                self.assertEqual(
                    snapshot,
                    (
                        list(data_impl.sources),
                        list(data_impl.unloaded),
                        list(workspace_impl.reorder_calls),
                        list(canvas_impl.attached),
                        len(canvas_impl.subscriptions),
                        shell_impl.refresh_calls,
                        list(shell_impl.menu_calls),
                        dict(canvas_impl.point_limits),
                    ),
                )
            finally:
                kernel.shutdown()


if __name__ == "__main__":
    unittest.main()
