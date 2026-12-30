# -*- coding: utf-8 -*-
"""`builtin.canvas` 插件清单、服务契约、自定义页宿主、内置渲染面与体渲染显示钩子。"""
from __future__ import annotations

import ast
import json
import unittest
from dataclasses import replace
from pathlib import Path

import numpy as np

from PyQt5.QtWidgets import QWidget

from bandscope.contracts.canvas import EventAction
from bandscope.contracts.errors import ContractError, ErrorCode, StalePluginInstanceError
from bandscope.contracts.services import CORE_CANVAS
from tests.support.plugin2_harness import HarnessKernel

from tests.builtin.test_canvas_helpers import (
    ContribPlugin,
    FakePageProvider,
    FakeViewController,
    MinimalViewController,
    ensure_app,
    install_harness_extension_owners,
    make_curve_snapshot,
    make_map_snapshot,
    make_page,
    make_volume_snapshot,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
CANVAS_DIR = REPO_ROOT / "bandscope" / "builtin" / "canvas"

ICANVAS_METHODS = (
    "acquire_overlay_layer",
    "map_2d_viewport_to_data",
    "map_2d_data_to_viewport",
    "pick_3d_ray",
    "sample_volume_along_ray",
    "map_3d_world_to_data",
    "map_3d_data_to_world",
    "map_3d_world_to_display",
    "activate_tool",
    "deactivate_tool",
    "active_tool",
    "attach_view",
    "detach_view",
    "set_view_focused",
    "attached_views",
    "capture_view_snapshot",
    "refresh_view",
    "health_check",
)


class CanvasPluginContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def test_plugin_manifest_and_entry_are_compliant(self):
        manifest = json.loads((CANVAS_DIR / "plugin.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["manifest_version"], 2)
        self.assertEqual(manifest["id"], "builtin.canvas")
        self.assertEqual(manifest["api_version"], "2.0")
        self.assertEqual(manifest["requires_app"], ">=2.0.0,<3.0.0")
        self.assertEqual(manifest["entry_point"], "entry:CanvasPlugin")
        module_name, symbol = manifest["entry_point"].split(":", 1)
        module_path = CANVAS_DIR / f"{module_name}.py"
        self.assertTrue(module_path.exists())
        tree = ast.parse(module_path.read_text(encoding="utf-8"))
        defined = {
            node.name
            for node in tree.body
            if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
        }
        self.assertIn(symbol, defined)
        services = {item["service_id"]: item for item in manifest["provides_services"]}
        self.assertIn("core.canvas", services)
        self.assertEqual(services["core.canvas"]["role"], "core_provider")
        self.assertEqual(services["core.canvas"]["version"], "2.0")
        self.assertEqual(len(manifest["contributes"]["canvas_test_surfaces"]), 2)
        # 与 R0 维护的随附清单条目一致（只读核对，不修改清单）。
        product = json.loads(
            (REPO_ROOT / "bandscope" / "builtin" / "product_manifest.json").read_text(encoding="utf-8")
        )
        entry = next(item for item in product["bundled_plugins"] if item["id"] == "builtin.canvas")
        self.assertEqual(entry["directory"], "canvas")
        # R0 在 Merge Gate 1 把已交付的随附插件从 in_progress 转为 implemented。
        self.assertEqual(entry["status"], "implemented")
        declared = {svc["service_id"] for svc in entry["provides_services"]}
        self.assertEqual(declared, set(services))
        self.assertEqual(
            entry["provides_services"][0]["role"], "core_provider"
        )

    def test_activation_registers_service_surfaces_and_cleans_up(self):
        kernel = HarnessKernel()
        from bandscope.builtin.canvas.entry import CanvasPlugin

        instance = kernel.activate(CanvasPlugin(), plugin_id="builtin.canvas")
        self.addCleanup(kernel.shutdown)
        service = kernel.service(CORE_CANVAS)
        self.assertIsNotNone(service)
        for name in ICANVAS_METHODS:
            self.assertTrue(callable(getattr(service, name, None)), f"缺少 ICanvasService 方法：{name}")
        self.assertTrue(service.health_check())
        self.assertEqual(tuple(service.attached_views()), ())
        providers = list(kernel.contributions("ext.canvas_test_surfaces"))
        self.assertEqual([p.surface_kind for p in providers], ["2d", "3d"])
        for provider in providers:
            surface = provider.create(view_id="selftest-surface")
            for name in (
                "overlay_layer",
                "overlays",
                "set_active_tool",
                "cancel_active_tool",
                "dispatch_pointer",
                "close",
            ):
                self.assertTrue(callable(getattr(surface, name, None)))
            self.assertEqual(surface.view_id, "selftest-surface")
            self.assertEqual(tuple(surface.overlays()), ())
            surface.close()
            surface.close()  # 幂等
        proxy = instance.context.get_service(CORE_CANVAS)
        self.assertTrue(proxy.health_check())
        instance.deactivate()
        self.assertIsNone(kernel.service(CORE_CANVAS))
        self.assertFalse(service.health_check())
        with self.assertRaises(StalePluginInstanceError):
            proxy.health_check()
        # 停用后上下文贡献亦失效。
        self.assertEqual(list(kernel.contributions("ext.canvas_test_surfaces")), [])

    def test_owner_scope_attributes_layers_and_release_removes_them(self):
        kernel = HarnessKernel()
        from bandscope.builtin.canvas.entry import CanvasPlugin

        kernel.activate(CanvasPlugin(), plugin_id="builtin.canvas")
        self.addCleanup(kernel.shutdown)
        service = kernel.service(CORE_CANVAS)
        with service.owner_scope("plug.owner"):
            layer = service.acquire_overlay_layer("view-x", "layer", z_order=70)
        self.assertEqual(layer.owner_plugin_id, "plug.owner")
        self.assertEqual(layer.z_order, 70.0)
        explicit = service.acquire_overlay_layer(
            "view-x", "layer", owner_plugin_id="plug.other"
        )
        self.assertEqual(explicit.owner_plugin_id, "plug.other")
        self.assertIsNot(layer, explicit)
        anonymous = service.acquire_overlay_layer("view-x", "layer")
        self.assertEqual(anonymous.owner_plugin_id, "anonymous")
        affected = service.release_owner("plug.owner")
        self.assertEqual(affected["affected_views"], ["view-x"])
        self.assertTrue(layer.released)
        self.assertFalse(explicit.released)


class CustomWidgetViewTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def setUp(self):
        self.kernel = HarnessKernel()
        install_harness_extension_owners(self.kernel)
        from bandscope.builtin.canvas.entry import CanvasPlugin

        self.canvas_instance = self.kernel.activate(CanvasPlugin(), plugin_id="builtin.canvas")
        self.canvas = self.kernel.service(CORE_CANVAS)
        self.addCleanup(self.kernel.shutdown)
        self.created_widgets = []

    def make_controller_factory(self, *, state=None, label="gen", fail_restore=False, counter=None):
        def factory(view_id, page, parent_widget, ctx):
            index = 0 if counter is None else len(counter)
            if counter is not None:
                counter.append(1)
            widget = QWidget(parent_widget if isinstance(parent_widget, QWidget) else None)
            widget.setObjectName(f"custom_page_{label}_{index}")
            self.created_widgets.append(widget)
            return FakeViewController(
                view_id,
                page,
                parent_widget,
                widget=widget,
                state=state or {"counter": 7},
                fail_restore=fail_restore if not callable(fail_restore) else fail_restore(index),
                label=f"{label}-{index}",
            )

        return factory

    def activate_pages(self, plugin_id="probe.pages", **provider_kwargs):
        provider = FakePageProvider("probe:custom", surface_kind="custom_widget", **provider_kwargs)
        plugin = ContribPlugin(page_types=[provider])
        self.kernel.activate(plugin, plugin_id=plugin_id)
        return provider, plugin

    def test_mount_custom_page_with_rounded_host_and_focus_outline(self):
        from bandscope.ui.surface_style import SURFACE_CORNER_RADIUS

        provider, plugin = self.activate_pages(controller_factory=self.make_controller_factory())
        parent = QWidget()
        self.addCleanup(parent.deleteLater)
        page = make_page("p-custom", "probe:custom", "probe.pages")
        controller = self.canvas.attach_view("vc", page, parent)
        attached = self.canvas._views["vc"].controller
        for name in ("widget", "export_view_state", "restore_view_state", "dispose"):
            self.assertTrue(callable(getattr(controller, name, None)), name)
        for internal_name in ("host", "surface", "controller", "provider", "page"):
            self.assertFalse(hasattr(controller, internal_name), internal_name)
        fake = provider.controllers[0]
        host = controller.widget()
        self.assertIs(host.parentWidget(), parent)
        self.assertEqual(host.objectName(), "canvas_view_host")
        self.assertEqual(host.corner_radius, SURFACE_CORNER_RADIUS)
        self.assertGreater(host.corner_radius, 0)
        self.assertIs(host.content, fake.widget())
        self.assertIs(fake.widget().parentWidget(), host)
        self.assertEqual(tuple(self.canvas.attached_views()), ("vc",))
        self.assertIsNone(attached.surface)
        self.assertIs(attached.controller, fake)
        self.assertEqual(provider.compute_calls, [])  # custom_widget 不走 compute_render_model
        host.resize(320, 240)
        host.show()
        self.app.processEvents()
        self.assertFalse(host.mask().isEmpty())
        self.assertEqual(host.focus_ring_width(), 1)
        self.canvas.set_view_focused("vc", True)
        self.assertTrue(host.is_focused())
        self.assertEqual(host.focus_ring_width(), 2)
        pixmap = host.grab()
        self.assertFalse(pixmap.isNull())
        self.assertEqual(fake.focus_events, [True])

    def test_theme_focus_page_update_forwarding_and_optional_hooks(self):
        provider, plugin = self.activate_pages(controller_factory=self.make_controller_factory())
        page = make_page("p-custom", "probe:custom", "probe.pages", title="first")
        controller = self.canvas.attach_view("vc", page, None)
        attached = self.canvas._views["vc"].controller
        fake = provider.controllers[0]
        fake.theme_events.clear()
        # 主题事件经事件总线到达画布服务并转发给页控制器与宿主。
        plugin.ctx.publish("shell.theme_changed", {"theme": "dark"})
        self.assertEqual(fake.theme_events, ["dark"])
        self.assertEqual(controller.widget().theme_name(), "dark")
        self.assertEqual(self.canvas.current_theme(), "dark")
        # 焦点转发。
        self.canvas.set_view_focused("vc", True)
        self.canvas.set_view_focused("vc", False)
        self.assertEqual(fake.focus_events, [True, False])
        # 页面更新转发。
        updated = replace(page, title="renamed")
        self.assertEqual(self.canvas.notify_page_updated(updated), 1)
        self.assertIs(attached.page, updated)
        self.assertEqual(fake.page_updates, [updated])
        self.assertEqual(self.canvas.notify_page_updated(make_page("unknown", "probe:custom", "probe.pages")), 0)
        # 最小控制器缺少可选钩子时仍可挂载/转发/销毁。
        provider_min, _ = self.activate_pages(
            "probe.pages.minimal",
            controller_factory=lambda v, p, parent, ctx: MinimalViewController(v, p, parent),
        )
        minimal = self.canvas.attach_view(
            "vc-min", make_page("p-min", "probe:custom", "probe.pages.minimal"), None
        )
        minimal_attached = self.canvas._views["vc-min"].controller
        self.canvas.set_view_focused("vc-min", True)
        plugin.ctx.publish("shell.theme_changed", {"theme": "light"})
        self.canvas.notify_page_updated(make_page("p-min", "probe:custom", "probe.pages.minimal"))
        self.assertEqual(minimal_attached.controller.disposed, 0)
        self.canvas.detach_view("vc-min")
        self.assertEqual(minimal_attached.controller.disposed, 1)
        self.assertIsNotNone(minimal)
        self.assertIsNotNone(provider_min)

    def test_invalid_custom_widget_releases_partial_mount_and_allows_retry(self):
        from PyQt5 import sip
        from PyQt5.QtCore import QCoreApplication, QEvent

        class BrokenController(MinimalViewController):
            def widget(self):
                return None

        provider, _ = self.activate_pages(
            controller_factory=lambda v, p, parent, ctx: BrokenController(v, p, parent)
        )
        parent = QWidget()
        self.addCleanup(parent.deleteLater)
        page = make_page("p-custom", "probe:custom", "probe.pages")
        with self.assertRaises(ContractError) as caught:
            self.canvas.attach_view("v7", page, parent)
        self.assertIs(caught.exception.code, ErrorCode.SURFACE_UNAVAILABLE)
        self.assertEqual(provider.controllers[0].disposed, 1)
        host = provider.controller_calls[0][2]
        QCoreApplication.sendPostedEvents(host, QEvent.DeferredDelete)
        self.assertTrue(sip.isdeleted(host))
        self.assertNotIn("v7", self.canvas.attached_views())
        self.assertIsNone(self.canvas.refresh_coordinator("v7"))
        provider.controller_factory = self.make_controller_factory()
        self.canvas.attach_view("v7", page, parent)
        self.assertIn("v7", self.canvas.attached_views())

    def test_detach_disposes_once_and_missing_provider_raises(self):
        provider, plugin = self.activate_pages(controller_factory=self.make_controller_factory())
        page = make_page("p-custom", "probe:custom", "probe.pages")
        controller = self.canvas.attach_view("vc", page, None)
        attached = self.canvas._views["vc"].controller
        fake = provider.controllers[0]
        self.canvas.detach_view("vc")
        self.assertEqual(fake.disposed, 1)
        self.assertTrue(attached.disposed)
        self.assertEqual(tuple(self.canvas.attached_views()), ())
        controller.dispose()
        self.assertEqual(fake.disposed, 1)
        # 插件停用后页型提供者从注册表消失：attach 返回 surface_unavailable。
        self.canvas_instance.context.contributions("ext.page_types")  # 仍可读
        self.kernel.instances()[-1].deactivate()
        with self.assertRaises(ContractError) as ctx:
            self.canvas.attach_view("vc2", page, None)
        self.assertIs(ctx.exception.code, ErrorCode.SURFACE_UNAVAILABLE)
        self.assertEqual(tuple(self.canvas.attached_views()), ())
        with self.assertRaises(ContractError) as ctx:
            self.canvas.attach_view("", page, None)
        self.assertIs(ctx.exception.code, ErrorCode.INVALID_PARAMS)

    def test_hot_reload_restores_view_state_then_clean_rebuild_on_failure(self):
        provider, plugin = self.activate_pages(controller_factory=self.make_controller_factory())
        page = make_page("p-custom", "probe:custom", "probe.pages")
        controller = self.canvas.attach_view("vc", page, None)
        gen1 = provider.controllers[0]
        gen1.state = {"counter": 11, "note": "preserved"}
        # 第一步：替换插件实例（旧贡献移除、新贡献注册）并热重载恢复状态。
        old_instance = self.kernel.instances()[-1]
        old_instance.deactivate()
        provider2, plugin2 = self.activate_pages(controller_factory=self.make_controller_factory(label="gen2"))
        reloaded = self.canvas.reload_owner_views("probe.pages")
        self.assertEqual(reloaded, ["vc"])
        gen2 = provider2.controllers[0]
        self.assertEqual(gen2.restored_states, [{"counter": 11, "note": "preserved"}])
        self.assertEqual(gen2.state, {"counter": 11, "note": "preserved"})
        self.assertEqual(gen1.disposed, 1)
        self.assertEqual(tuple(self.canvas.attached_views()), ("vc",))
        self.assertIs(self.canvas._views["vc"].controller.controller, gen2)
        self.assertIs(gen2.widget().parentWidget(), self.canvas._views["vc"].host)

        # 第二步：恢复抛错 -> 干净重建且不崩溃。
        gen2.state = {"counter": 99}
        self.kernel.instances()[-1].deactivate()
        counter = []
        provider3, plugin3 = self.activate_pages(
            controller_factory=self.make_controller_factory(
                label="gen3",
                fail_restore=lambda index: index == 0,
                counter=counter,
            )
        )
        reloaded = self.canvas.reload_owner_views("probe.pages")
        self.assertEqual(reloaded, ["vc"])
        self.assertEqual(len(provider3.controllers), 2)
        failed, fresh = provider3.controllers
        self.assertEqual(failed.restored_states, [{"counter": 99}])
        self.assertEqual(failed.disposed, 1)
        self.assertEqual(fresh.restored_states, [])
        self.assertEqual(fresh.disposed, 0)
        self.assertIs(self.canvas._views["vc"].controller.controller, fresh)
        self.assertTrue(self.canvas.health_check())


class BuiltinSurfaceAttachmentTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def setUp(self):
        self.kernel = HarnessKernel()
        install_harness_extension_owners(self.kernel)
        from bandscope.builtin.canvas.entry import CanvasPlugin

        self.kernel.activate(CanvasPlugin(), plugin_id="builtin.canvas")
        self.canvas = self.kernel.service(CORE_CANVAS)
        self.addCleanup(self.kernel.shutdown)

    def test_refresh_view_recomputes_and_unknown_view_is_silent(self):
        provider = FakePageProvider(
            "probe:map2d",
            surface_kind="2d",
            model_factory=lambda page: make_map_snapshot(),
        )
        self.kernel.activate(
            ContribPlugin(page_types=[provider]), plugin_id="probe.refresh"
        )
        self.canvas.attach_view(
            "vr", make_page("pr", "probe:map2d", "probe.refresh"), None
        )
        before = len(provider.compute_calls)
        self.canvas.refresh_view("missing-view")
        self.assertEqual(len(provider.compute_calls), before)
        self.canvas.refresh_view("vr")
        self.assertEqual(len(provider.compute_calls), before + 1)
        self.canvas.shutdown()
        self.canvas.refresh_view("vr")

    def test_2d_surface_consumes_display_metadata_and_enhancement(self):
        base = make_map_snapshot()
        shape = tuple(np.asarray(base.array).shape)
        fields = {
            "active": True,
            "color": np.full(shape, 0.5, dtype=np.float64),
            "alpha": np.full(shape, 0.75, dtype=np.float64),
        }
        model = replace(
            base,
            metadata={
                "colormap": "viridis",
                "display_style": {"levels": (0.0, 50.0, 100.0)},
                "enhancement": fields,
            },
        )
        provider = FakePageProvider("probe:map2d", surface_kind="2d", model=model)
        self.kernel.activate(
            ContribPlugin(page_types=[provider]), plugin_id="probe.displaymeta"
        )
        self.canvas.attach_view(
            "vm", make_page("pm", "probe:map2d", "probe.displaymeta"), None
        )
        surface = self.canvas._views["vm"].controller.surface
        record = surface._map_record
        self.assertEqual(record["cmap"], "viridis")
        self.assertEqual(record["display_style"]["levels"], (0.0, 50.0, 100.0))
        self.assertIsNotNone(record["rgba"])
        self.assertEqual(tuple(record["rgba"].shape), (shape[0], shape[1], 4))
        self.assertEqual(tuple(record["enhancement"]["alpha"].shape), shape)
        self.assertTrue(surface._snapshot.metadata["enhancement"]["active"])

    def test_builtin_1d_2d_3d_surfaces_companion_and_isolation(self):
        from bandscope.builtin.canvas.surfaces import BuiltinSurface2D, BuiltinSurface3D
        from bandscope.ui.surface_style import SURFACE_CORNER_RADIUS

        companions = []

        def make_companion(view_id, page, parent_widget, ctx):
            companion = FakeViewController(
                view_id, page, parent_widget, state={"view": page.page_id}
            )
            companions.append(companion)
            return companion

        providers = [
            FakePageProvider("probe:curve1d", surface_kind="1d", model=make_curve_snapshot()),
            FakePageProvider("probe:map2d", surface_kind="2d", model=make_map_snapshot()),
            FakePageProvider("probe:vol3d", surface_kind="3d", model=make_volume_snapshot()),
            FakePageProvider("probe:badcompute", surface_kind="2d", fail_compute=True),
            FakePageProvider("probe:badcontroller", surface_kind="2d", model=make_map_snapshot(), fail_controller=True),
        ]
        # create_view_controller 默认返回 FakeViewController；给前三个页面提供带 widget 的伴随控制器。
        for provider in providers[:3]:
            provider.controller_factory = make_companion
        self.kernel.activate(
            ContribPlugin(page_types=providers), plugin_id="probe.pages"
        )
        owners = ["probe.pages"] * 5

        c1 = self.canvas.attach_view(
            "v1", make_page("p1", "probe:curve1d", owners[0]), None
        )
        c2 = self.canvas.attach_view(
            "v2", make_page("p2", "probe:map2d", owners[1]), None
        )
        c3 = self.canvas.attach_view(
            "v3", make_page("p3", "probe:vol3d", owners[2]), None
        )
        self.assertEqual(tuple(self.canvas.attached_views()), ("v1", "v2", "v3"))
        # 1D：真实 2D 画布画曲线，伴随控制器界面挂到宿主布局。
        v1 = self.canvas._views["v1"].controller
        v2 = self.canvas._views["v2"].controller
        v3 = self.canvas._views["v3"].controller
        s1, s2, s3 = v1.surface, v2.surface, v3.surface
        self.assertIsInstance(s1, BuiltinSurface2D)
        self.assertIsInstance(s2, BuiltinSurface2D)
        self.assertIsInstance(s3, BuiltinSurface3D)
        self.assertTrue(s1.ax.lines)
        self.assertTrue(s2.ax.images)
        self.assertEqual(s2.canvas.corner_radius, SURFACE_CORNER_RADIUS)
        self.assertIs(s2.axis_title_state, self.canvas.axis_title_state)
        self.assertIsNotNone(s2.slice_locator)
        self.assertEqual(v2.host.layout().count(), 2)
        self.assertIs(companions[1].widget().parentWidget(), v2.host)
        # 2D 服务映射与页面渲染模型调用。
        vp = self.canvas.map_2d_data_to_viewport("v2", 0.4, 0.0)
        self.assertIsNotNone(vp)
        back = self.canvas.map_2d_viewport_to_data("v2", vp[0], vp[1])
        self.assertAlmostEqual(back[0], 0.4, places=6)
        self.assertAlmostEqual(back[1], 0.0, places=6)
        compute_page, data_service = providers[1].compute_calls[0]
        self.assertEqual(compute_page.page_id, "p2")
        self.assertIsNone(data_service)  # harness 未提供 core.data 时允许为 None
        # 2D 视图状态导出/恢复（翻转）。
        state = c2.export_view_state()
        self.assertEqual(state["schema_version"], 1)
        self.assertEqual(state["surface_kind"], "2d")
        self.assertFalse(s2._e_flipped)
        flipped_state = dict(state, surface=dict(state["surface"], e_flipped=True))
        c2.restore_view_state(flipped_state)
        self.assertTrue(s2._e_flipped)
        # 3D 离屏数学后端；服务采样。
        self.assertFalse(s3.native_backend)
        ray = self.canvas.pick_3d_ray("v3", 400.0, 300.0)
        profile = self.canvas.sample_volume_along_ray("v3", ray, samples=9)
        self.assertEqual(profile.sample_count, 9)
        # 主题/焦点转发到伴随控制器。
        shell_theme_events_before = len(companions[1].theme_events)
        self.canvas.set_theme("dark")
        self.assertEqual(len(companions[1].theme_events), shell_theme_events_before + 1)
        self.assertEqual(companions[1].theme_events[-1], "dark")
        self.canvas.set_view_focused("v2", True)
        self.assertEqual(companions[1].focus_events[-1], True)
        # 首帧失败必须撤回本次挂载。内置面仍可在非必需的伴随控件创建失败时独立绘制。
        with self.assertRaisesRegex(ContractError, "probe compute failure") as error:
            self.canvas.attach_view("v4", make_page("p4", "probe:badcompute", "probe.pages"), None)
        self.assertIs(error.exception.code, ErrorCode.SURFACE_UNAVAILABLE)
        self.assertNotIn("v4", self.canvas.attached_views())
        self.assertIsNone(self.canvas.refresh_coordinator("v4"))
        self.assertNotIn("v4", self.canvas._view_request_tokens)
        self.assertNotIn("v4", self.canvas._view_display_cache)
        self.assertEqual(providers[3].controllers[0].disposed, 1)
        self.assertEqual(self.canvas.focused_view_id(), "v2")
        c5 = self.canvas.attach_view(
            "v5", make_page("p5", "probe:badcontroller", "probe.pages"), None
        )
        self.assertIsNotNone(c5.widget())
        self.assertIsNotNone(self.canvas._views["v5"].controller.surface)
        self.assertIsNone(self.canvas._views["v5"].controller.controller)
        self.assertTrue(self.canvas.health_check())
        self.assertEqual(len(self.canvas.attached_views()), 4)
        # detach 同时销毁内置渲染面与伴随控制器。
        self.canvas.detach_view("v2")
        self.assertEqual(companions[1].disposed, 1)
        self.assertTrue(s2._closed)
        self.assertEqual(tuple(self.canvas.attached_views()), ("v1", "v3", "v5"))
        # 设置页面更新重算内置模型。
        updated_page = make_page("p3", "probe:vol3d", "probe.pages", title="updated 3d")
        self.assertEqual(self.canvas.notify_page_updated(updated_page), 1)
        self.assertEqual(len(providers[2].compute_calls), 2)
        self.assertEqual(providers[2].compute_calls[-1][0].title, "updated 3d")


class FakeDisplayHook:
    def __init__(
        self,
        hook_id,
        *,
        owner_plugin_id="",
        multiplier=None,
        raises=False,
        bad_shape=False,
        mutate=False,
    ):
        self.hook_id = hook_id
        self.owner_plugin_id = owner_plugin_id
        self.multiplier = multiplier
        self.raises = raises
        self.bad_shape = bad_shape
        self.mutate = mutate
        self.calls = []

    def energy_opacity_multiplier(self, energy_values, display_range):
        self.calls.append((np.array(energy_values, copy=True), tuple(display_range)))
        if self.mutate:
            energy_values[:] = -123.0
        if self.raises:
            raise RuntimeError("probe hook failure")
        if self.bad_shape:
            return np.ones((2,), dtype=np.float64)
        if self.multiplier is None:
            return np.linspace(0.5, 1.5, int(np.asarray(energy_values).size))
        return np.asarray(self.multiplier, dtype=np.float64)


class VolumeDisplayHookTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def setUp(self):
        self.kernel = HarnessKernel()
        install_harness_extension_owners(self.kernel)
        from bandscope.builtin.canvas.entry import CanvasPlugin

        self.kernel.activate(CanvasPlugin(), plugin_id="builtin.canvas")
        self.canvas = self.kernel.service(CORE_CANVAS)
        self.addCleanup(self.kernel.shutdown)
        self.snapshot = make_volume_snapshot(shape=(9, 7, 5))
        self.energy = np.asarray(self.snapshot.axes[2].values, dtype=np.float64)

    def test_hooks_combine_multiply_and_skip_failures(self):
        hook1 = FakeDisplayHook(
            "h1",
            owner_plugin_id="probe.hooks",
            multiplier=np.full(self.energy.size, 0.5),
            mutate=True,
        )
        hook2 = FakeDisplayHook(
            "h2", multiplier=np.linspace(0.0, 2.0, self.energy.size)
        )
        provider = FakePageProvider("probe:vol3d", surface_kind="3d", model=self.snapshot)
        self.kernel.activate(
            ContribPlugin(page_types=[provider], volume_hooks=[hook1, hook2]),
            plugin_id="probe.hooks.plugin",
        )
        controller = self.canvas.attach_view(
            "v3", make_page("p3", "probe:vol3d", "probe.hooks.plugin"), None
        )
        surface = self.canvas._views["v3"].controller.surface
        self.assertIsNotNone(controller.widget())
        self.assertIsNotNone(surface.volume_opacity_multiplier)
        expected = np.full(self.energy.size, 0.5) * np.linspace(
            0.0, 2.0, self.energy.size
        )
        np.testing.assert_allclose(surface.volume_opacity_multiplier, expected, atol=1e-12)
        self.assertEqual(len(hook1.calls), 1)
        self.assertEqual(len(hook2.calls), 1)
        # 钩子拿到能量轴副本与显示范围（能量轴首末值），修改副本不影响原始轴。
        np.testing.assert_allclose(hook1.calls[0][0], self.energy, atol=1e-12)
        self.assertEqual(
            hook1.calls[0][1], (float(self.energy.min()), float(self.energy.max()))
        )
        np.testing.assert_allclose(
            np.asarray(self.snapshot.axes[2].values, dtype=float), self.energy, atol=1e-12
        )
        # 异常钩子与形状不匹配钩子被跳过，不破坏已有有效倍率。
        hook_bad = FakeDisplayHook("bad", raises=True)
        hook_shape = FakeDisplayHook("shape", bad_shape=True)
        self.kernel.activate(
            ContribPlugin(volume_hooks=[hook_bad, hook_shape]),
            plugin_id="probe.badhooks",
        )
        self.assertEqual(self.canvas.refresh_volume_display(), 1)
        np.testing.assert_allclose(surface.volume_opacity_multiplier, expected, atol=1e-12)
        # 停用含钩子的插件后重算：倍率只剩剩余钩子（这里两个有效钩子都来自同一插件，
        # 单独再验证一个插件卸载后钩子被移除）。
        self.kernel.instances()[-1].deactivate()
        self.assertEqual(self.canvas.refresh_volume_display(), 1)
        np.testing.assert_allclose(surface.volume_opacity_multiplier, expected, atol=1e-12)

    def test_release_owner_removes_hooks_and_refreshes_3d_display(self):
        hook = FakeDisplayHook(
            "hook.owner", owner_plugin_id="probe.hookowner", multiplier=np.full(self.energy.size, 0.25)
        )
        self.kernel.activate(
            ContribPlugin(
                page_types=[
                    FakePageProvider("probe:vol3d", surface_kind="3d", model=self.snapshot)
                ],
            ),
            plugin_id="probe.volume.pages",
        )
        self.kernel.activate(
            ContribPlugin(volume_hooks=[hook]), plugin_id="probe.hookowner"
        )
        controller = self.canvas.attach_view(
            "v3", make_page("ph", "probe:vol3d", "probe.volume.pages"), None
        )
        surface = self.canvas._views["v3"].controller.surface
        self.assertIsNotNone(controller.widget())
        np.testing.assert_allclose(
            surface.volume_opacity_multiplier, np.full(self.energy.size, 0.25), atol=1e-12
        )
        # 只释放钩子 owner：页面视图不归属该 owner，不被卸载；倍率恢复为空。
        summary = self.canvas.release_owner("probe.hookowner")
        self.assertEqual(summary["views_detached"], 0)
        self.assertTrue(hook.calls)
        self.assertIsNone(surface.volume_opacity_multiplier)
        self.assertEqual(tuple(self.canvas.attached_views()), ("v3",))
        self.assertTrue(self.canvas.health_check())


if __name__ == "__main__":
    unittest.main()
