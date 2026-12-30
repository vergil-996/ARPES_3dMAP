# -*- coding: utf-8 -*-
"""``builtin.workspace`` 服务与生命周期回归（纯模型 + 测试替身，不需要 QApplication）。"""
from __future__ import annotations

import json
import os
import unittest
from pathlib import Path
from unittest import mock

from bandscope.contracts.errors import ErrorCode, StalePluginInstanceError
from bandscope.contracts.plugin import BandScopePlugin, ServiceRole
from bandscope.contracts.services import (
    CORE_CANVAS,
    CORE_WORKSPACE,
    EVENT_WORKSPACE_FOCUS_CHANGED,
    EVENT_WORKSPACE_PAGE_CREATED,
    EVENT_WORKSPACE_PAGE_DELETED,
    EVENT_WORKSPACE_PAGE_UPDATED,
    EVENT_WORKSPACE_SOURCE_CHANGED,
    EVENT_WORKSPACE_VIEW_CLOSED,
    EVENT_WORKSPACE_VIEW_OPENED,
    EXT_SHELL_REGIONS,
    MAX_VIEWS,
    ViewState,
)
from tests.builtin.test_workspace_support import (
    FakeCanvasService,
    SynthPageTypeProvider,
    make_workspace,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


def source_provider(**kwargs):
    return SynthPageTypeProvider("test:source", display_name="源页", **kwargs)


def child_provider(**kwargs):
    return SynthPageTypeProvider("test:child", display_name="子页", **kwargs)


def free_provider(**kwargs):
    return SynthPageTypeProvider(
        "test:free",
        display_name="自由页",
        requires_source=False,
        **kwargs,
    )


class WorkspaceManifestTests(unittest.TestCase):
    def test_plugin_json_is_v2_core_provider(self):
        path = REPO_ROOT / "bandscope" / "builtin" / "workspace" / "plugin.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(data["manifest_version"], 2)
        self.assertEqual(data["id"], "builtin.workspace")
        self.assertEqual(data["api_version"], "2.0")
        self.assertEqual(data["requires_app"], ">=2.0.0,<3.0.0")
        self.assertEqual(data["entry_point"], "entry:WorkspacePlugin")
        provides = data["provides_services"]
        self.assertEqual(len(provides), 1)
        self.assertEqual(provides[0]["service_id"], CORE_WORKSPACE)
        self.assertEqual(provides[0]["version"], "2.0")
        self.assertEqual(provides[0]["role"], ServiceRole.CORE_PROVIDER.value)
        self.assertIn("region.left.pages", data["contributes"]["shell_regions"])
        self.assertIn("region.center.views", data["contributes"]["shell_regions"])

    def test_entry_point_symbol_exists(self):
        from bandscope.builtin.workspace.entry import WorkspacePlugin

        self.assertTrue(issubclass(WorkspacePlugin, BandScopePlugin))


class WorkspaceFixture(unittest.TestCase):
    def setUp(self):
        self.src = source_provider()
        self.child = child_provider()
        self.free = free_provider()
        self.env = make_workspace([self.src, self.child, self.free])
        self.kernel = self.env.kernel
        self.service = self.env.service
        self.ws = self.env.proxy

    def tearDown(self):
        if self.env.workspace_instance.active:
            self.env.workspace_instance.deactivate()

    def add_source(self, sid="A", **kwargs):
        receipt = self.ws.register_source(source_id=sid, **kwargs)
        self.assertTrue(receipt.ok, receipt.message)
        return receipt

    def make_page(self, kind="test:source", *, source_id="A", title="页面", **kwargs):
        kwargs.setdefault("open_view", False)
        kwargs.setdefault("activate", False)
        receipt = self.ws.create_page(kind, source_id=source_id, title=title, **kwargs)
        self.assertTrue(receipt.ok, receipt.message)
        self.assertTrue(receipt.page_registered)
        return receipt


class WorkspaceLifecycleTests(WorkspaceFixture):
    def test_activate_registers_service_and_both_regions(self):
        from bandscope.contracts.ui import REGION_IDS

        self.assertTrue(self.service.health_check())
        regions = self.kernel.contributions(EXT_SHELL_REGIONS)
        self.assertEqual({item.region_id for item in regions}, set(REGION_IDS))
        self.assertTrue(all(callable(item.factory) for item in regions))
        self.assertIsNotNone(self.env.workspace_instance.context.get_service(CORE_WORKSPACE))

    def test_deactivate_releases_resources_and_seals_service(self):
        self.add_source("A")
        created = self.ws.create_page("test:source", source_id="A", title="主页", open_view=True, activate=True)
        self.assertTrue(created.ok)
        view_id = created.view_id
        self.assertIn(view_id, self.env.canvas.attached_views())
        raw_service = self.env.service
        self.env.workspace_instance.deactivate()
        self.assertEqual(self.kernel.service(CORE_WORKSPACE), None)
        self.assertEqual(self.kernel.contributions(EXT_SHELL_REGIONS), [])
        self.assertEqual(self.env.canvas.attached_views(), ())
        self.assertEqual(self.env.canvas.detach_calls[-1], (view_id, "plugin_unloaded"))
        self.assertFalse(raw_service.health_check())
        self.assertEqual(tuple(raw_service.list_sources()), ())
        self.assertEqual(tuple(raw_service.list_pages()), ())
        self.assertEqual(tuple(raw_service.list_views()), ())
        self.assertIsNone(raw_service.active_source_id())
        stale = raw_service.open_empty_view()
        self.assertFalse(stale.ok)
        self.assertEqual(stale.code, ErrorCode.STALE_INSTANCE.value)
        stale_update = raw_service.update_page_params(created.page_id, {"rotation_deg": 12.0})
        self.assertFalse(stale_update.ok)
        self.assertEqual(stale_update.code, ErrorCode.STALE_INSTANCE.value)
        with self.assertRaises(StalePluginInstanceError):
            self.env.workspace_instance.context.get_service(CORE_WORKSPACE)


class WorkspaceSourceTests(WorkspaceFixture):
    def test_new_source_and_unload_restore_slots_and_controller_state(self):
        self.add_source("A")
        home = self.make_page(open_view=True, activate=True)
        empty = self.ws.open_empty_view(activate=False)
        other = self.make_page(open_view=True, activate=True)
        self.assertTrue(self.ws.swap_views(empty.view_id, home.view_id).ok)
        self.assertTrue(self.ws.set_view_zoomed(home.view_id, True).ok)
        before = tuple(self.ws.list_views())
        canvas = self.env.canvas
        old = canvas.attached[home.view_id][1]
        old.view_state = {"camera": [3, 2, 1]}

        self.add_source("B")
        self.assertEqual(canvas.attached_views(), ())
        self.assertEqual(old.disposed, 1)
        self.assertIsNone(self.ws.active_view())
        new = self.make_page(source_id="B", activate=True)
        self.assertEqual([v.page_id for v in self.ws.list_views()], [new.page_id])
        self.assertTrue(self.ws.open_empty_view().ok)
        self.assertTrue(self.ws.unregister_source("B").ok)
        self.assertEqual(tuple(self.ws.list_views()), before)
        self.assertEqual(self.ws.active_page().page_id, other.page_id)
        self.assertEqual(set(canvas.attached_views()), {home.view_id, other.view_id})
        self.assertEqual(canvas.attached[home.view_id][1].view_state, old.view_state)
        self.assertIsNot(canvas.attached[home.view_id][1], old)
        self.assertTrue(self.service.health_check())

    def test_switch_grid_failure_leaves_old_grid_and_allows_retry(self):
        self.add_source("A")
        first = self.make_page(open_view=True, activate=True)
        second = self.make_page(open_view=True, activate=True)
        self.add_source("B")
        current = self.make_page(source_id="B", activate=True)
        self.ws.open_empty_view(activate=False)
        self.ws.set_view_zoomed(current.view_id, True)
        before = tuple(self.ws.list_views())
        canvas = self.env.canvas
        old = canvas.attached[current.view_id][1]
        attach = canvas.attach_view
        events = (EVENT_WORKSPACE_VIEW_OPENED, EVENT_WORKSPACE_VIEW_CLOSED,
                  EVENT_WORKSPACE_FOCUS_CHANGED, EVENT_WORKSPACE_SOURCE_CHANGED)
        counts = [len(self.kernel.events(topic)) for topic in events]

        def fail_second(vid, page, parent):
            controller = attach(vid, page, parent)
            if page.page_id == second.page_id:
                raise RuntimeError("第二格首帧失败")
            return controller

        with mock.patch.object(canvas, "attach_view", side_effect=fail_second):
            result = self.ws.switch_source("A")
        self.assertFalse(result.ok)
        self.assertIn("第二格首帧失败", result.message)
        with mock.patch.object(type(old), "restore_view_state", side_effect=RuntimeError("恢复相机失败")):
            result = self.ws.switch_source("A")
        self.assertFalse(result.ok)
        self.assertIn("恢复相机失败", result.message)
        self.assertEqual(self.ws.active_source_id(), "B")
        self.assertEqual(tuple(self.ws.list_views()), before)
        self.assertEqual(canvas.attached_views(), (current.view_id,))
        self.assertIs(canvas.attached[current.view_id][1], old)
        self.assertEqual([len(self.kernel.events(topic)) for topic in events], counts)
        self.assertTrue(self.ws.switch_source("A").ok)
        self.assertEqual([v.page_id for v in self.ws.list_views()], [first.page_id, second.page_id])
        self.assertTrue(self.service.health_check())

    def test_background_deletion_and_closed_last_slot_survive_switch(self):
        self.add_source("A")
        root = self.make_page(open_view=True, activate=True)
        child = self.make_page("test:child", parent_page_id=root.page_id, open_view=True, activate=True)
        self.ws.set_view_zoomed(child.view_id, True)
        self.add_source("B")
        home_b = self.make_page(source_id="B", activate=True)
        self.assertTrue(self.ws.close_view(home_b.view_id).ok)
        self.assertTrue(self.ws.delete_page(child.page_id).ok)
        self.assertTrue(self.ws.switch_source("A").ok)
        self.assertEqual([v.page_id for v in self.ws.list_views()], [root.page_id])
        self.assertEqual(self.ws.active_page().page_id, root.page_id)
        self.assertFalse(self.ws.active_view().is_zoomed)
        self.assertTrue(self.ws.switch_source("B").ok)
        self.assertFalse(self.ws.list_views())
        self.assertEqual(self.service.current_page().page_id, home_b.page_id)
        self.assertTrue(self.ws.activate_page(home_b.page_id).ok)
        self.assertEqual(self.ws.active_source_id(), "B")

    def test_cross_source_page_activation_uses_destination_slot_and_latest_params(self):
        self.add_source("A")
        root = self.make_page(open_view=True, activate=True)
        self.make_page(open_view=True, activate=True)
        child = self.make_page("test:child", parent_page_id=root.page_id)
        self.env.canvas.attached[root.view_id][1].view_state = {"frame": 1}
        self.add_source("B")
        self.make_page(source_id="B", activate=True)
        self.ws.open_empty_view()
        before_b = tuple(self.ws.list_views())
        self.assertTrue(self.ws.update_page_params(root.page_id, {"frame": 2}).ok)
        self.assertTrue(self.ws.activate_page(child.page_id).ok)
        self.assertEqual(self.ws.active_source_id(), "A")
        self.assertEqual([v.page_id for v in self.ws.list_views()], [root.page_id, child.page_id])
        self.assertEqual(self.ws.active_page().page_id, child.page_id)
        page, controller = self.env.canvas.attached[root.view_id]
        self.assertEqual(page.provenance["params"]["frame"], 2)
        self.assertNotIn("frame", controller.view_state)
        self.assertTrue(self.ws.switch_source("B").ok)
        self.assertEqual(tuple(self.ws.list_views()), before_b)

    def test_unload_with_insufficient_memory_preserves_grid_for_retry(self):
        self.add_source("A")
        self.make_page(open_view=True, activate=True)
        self.ws.open_empty_view()
        before = tuple(self.ws.list_views())
        self.add_source("B")
        self.make_page(source_id="B", activate=True)
        with mock.patch.object(self.service, "_view_admission", return_value=False):
            self.assertTrue(self.ws.unregister_source("B").ok)
        self.assertEqual(self.ws.active_source_id(), "A")
        self.assertFalse(self.ws.list_views())
        self.assertTrue(self.ws.switch_source("A").ok)
        self.assertEqual(tuple(self.ws.list_views()), before)

    def test_reloading_inactive_page_provider_waits_for_its_grid(self):
        self.add_source("A")
        page = self.make_page(open_view=True, activate=True)
        plugin = self.ws.get_page(page.page_id).owner_plugin_id
        self.service._unload_plugin_views(plugin, reason="replaced")
        self.assertFalse(self.ws.list_views())
        self.add_source("B")
        current = self.make_page(source_id="B", activate=True)
        self.service._restore_pending_views(plugin, reload_complete=True)
        self.assertEqual(self.env.canvas.attached_views(), (current.view_id,))
        self.assertTrue(self.ws.switch_source("A").ok)
        self.assertEqual(self.env.canvas.attached_views(), (page.view_id,))
        self.assertEqual(self.ws.active_page().page_id, page.page_id)

    def test_register_and_switch_two_sources(self):
        self.add_source("A", display_name="甲", file_path=r"C:\data\alpha.npz", shape=(4, 5), dims=("x", "y"))
        self.add_source("B", display_name="乙", file_path=r"C:\data\beta.mat")
        sources = self.ws.list_sources()
        self.assertEqual([s.source_id for s in sources], ["A", "B"])
        self.assertFalse(sources[0].is_active)
        self.assertTrue(sources[1].is_active)
        self.assertEqual(sources[0].shape, (4, 5))
        self.assertEqual(sources[0].display_name, "甲")
        self.assertEqual(self.ws.active_source_id(), "B")
        self.assertEqual(self.kernel.events(EVENT_WORKSPACE_SOURCE_CHANGED)[-1][1]["source_id"], "B")

        a_page = self.make_page("test:source", source_id="A", title="甲主页").page_id
        b_page = self.make_page("test:source", source_id="B", title="乙主页").page_id
        self.assertEqual([p.page_id for p in self.ws.list_pages("A")], [a_page])
        self.assertEqual([p.page_id for p in self.ws.list_pages("B")], [b_page])
        self.assertEqual(len(self.ws.list_pages()), 2)

        switched = self.ws.switch_source("A")
        self.assertTrue(switched.ok)
        self.assertEqual(switched.source_id, "A")
        self.assertEqual(switched.page_id, a_page)
        self.assertEqual(self.ws.active_source_id(), "A")
        self.assertEqual(self.ws.active_page().page_id, a_page)
        self.assertEqual(self.kernel.events(EVENT_WORKSPACE_SOURCE_CHANGED)[-1][1]["source_id"], "A")

        again = self.ws.switch_source("A")
        self.assertTrue(again.ok)
        self.assertFalse(again.focused)

        missing = self.ws.switch_source("missing")
        self.assertFalse(missing.ok)
        self.assertEqual(missing.code, ErrorCode.SOURCE_NOT_FOUND.value)

    def test_register_source_validation_and_default_name(self):
        first = self.ws.register_source(display_name="", file_path=r"C:\dir\sample.npz")
        self.assertTrue(first.ok)
        self.assertEqual(self.ws.list_sources()[0].display_name, "sample")
        duplicate = self.ws.register_source(source_id=first.source_id)
        self.assertFalse(duplicate.ok)
        self.assertEqual(duplicate.code, ErrorCode.INVALID_PARAMS.value)
        bad = self.ws.register_source(source_id="bad", shape=("oops",))
        self.assertFalse(bad.ok)
        self.assertEqual(bad.code, ErrorCode.INVALID_PARAMS.value)

    def test_rename_source_unique_and_revert_default(self):
        self.add_source("A", display_name="甲")
        self.add_source("B", display_name="乙")
        receipt = self.ws.rename_source("B", "甲")
        self.assertTrue(receipt.ok)
        names = {s.source_id: s.display_name for s in self.ws.list_sources()}
        self.assertEqual(names["B"], "甲_2")
        reverted = self.ws.rename_source("B", "")
        self.assertTrue(reverted.ok)
        self.assertEqual({s.source_id: s.display_name for s in self.ws.list_sources()}["B"], "乙")
        missing = self.ws.rename_source("missing", "x")
        self.assertEqual(missing.code, ErrorCode.SOURCE_NOT_FOUND.value)


class WorkspacePageTests(WorkspaceFixture):
    def test_unknown_page_kind_is_rejected(self):
        receipt = self.ws.create_page("test:unknown")
        self.assertFalse(receipt.ok)
        self.assertEqual(receipt.code, ErrorCode.UNSUPPORTED_PAGE_KIND.value)
        self.assertFalse(receipt.page_registered)

    def test_requires_source_page_without_any_source_is_rejected(self):
        receipt = self.ws.create_page("test:source")
        self.assertFalse(receipt.ok)
        self.assertEqual(receipt.code, ErrorCode.SOURCE_NOT_FOUND.value)
        free = self.ws.create_page("test:free", title="自由画布")
        self.assertTrue(free.ok)
        self.assertIsNone(self.ws.get_page(free.page_id).source_id)

    def test_create_page_uses_registered_provider_and_init_args(self):
        self.add_source("A")
        receipt = self.ws.create_page(
            "test:source",
            source_id="A",
            title="主线",
            params={"tags": ["x"], "data_scope_label": "full"},
            open_view=False,
            activate=False,
        )
        self.assertTrue(receipt.ok)
        page = self.ws.get_page(receipt.page_id)
        self.assertEqual(page.page_kind, "test:source")
        self.assertEqual(page.owner_plugin_id, "test.pages")
        self.assertEqual(page.source_id, "A")
        self.assertEqual(page.title, "主线")
        self.assertEqual(page.provenance["params"]["tags"], ["x"])
        self.assertEqual(page.provenance["params"]["marker"], f"init:{receipt.page_id}")
        self.assertTrue(page.provenance.get("root_page"))
        args = self.src.init_args[receipt.page_id]
        self.assertEqual(args["page_kind"], "test:source")
        self.assertEqual(args["source_id"], "A")
        self.assertEqual(args["params"]["data_scope_label"], "full")
        self.assertTrue(self.kernel.events(EVENT_WORKSPACE_PAGE_CREATED))

        defaulted = self.ws.create_page("test:source", title="默认来源")
        self.assertTrue(defaulted.ok)
        self.assertEqual(self.ws.get_page(defaulted.page_id).source_id, "A")

    def test_create_page_unique_title_parent_validation_and_provider_failure(self):
        self.add_source("A")
        first = self.make_page("test:source", title="同名")
        second = self.make_page("test:source", title="同名")
        self.assertEqual(self.ws.get_page(first.page_id).title, "同名")
        self.assertEqual(self.ws.get_page(second.page_id).title, "同名_2")

        missing_parent = self.ws.create_page("test:child", source_id="A", parent_page_id="nope")
        self.assertFalse(missing_parent.ok)
        self.assertEqual(missing_parent.code, ErrorCode.PAGE_NOT_FOUND.value)

        child = self.ws.create_page("test:child", source_id="A", parent_page_id=first.page_id, title="子页")
        self.assertTrue(child.ok)
        self.assertEqual(self.ws.get_page(child.page_id).parent_page_id, first.page_id)

        self.add_source("B")
        wrong_source = self.ws.create_page("test:child", source_id="B", parent_page_id=first.page_id)
        self.assertFalse(wrong_source.ok)
        self.assertEqual(wrong_source.code, ErrorCode.INVALID_PARAMS.value)

        self.src.fail_on_init = True
        before = len(self.ws.list_pages())
        failed = self.ws.create_page("test:source", source_id="A", title="失败页")
        self.assertFalse(failed.ok)
        self.assertEqual(failed.code, ErrorCode.INVALID_PARAMS.value)
        self.assertIsNone(failed.page_id)
        self.assertEqual(len(self.ws.list_pages()), before)

    def test_background_create_page_never_steals_focus(self):
        self.add_source("A")
        p1 = self.make_page("test:source", title="一", open_view=True, activate=True)
        view1 = p1.view_id
        self.assertEqual(len(self.ws.list_views()), 1)

        p2 = self.make_page("test:source", title="二", open_view=False, activate=False)
        self.assertFalse(p2.view_opened)
        self.assertFalse(p2.focused)
        self.assertEqual(self.ws.active_view().view_id, view1)
        self.assertEqual(self.ws.active_page().page_id, p1.page_id)
        self.assertEqual(len(self.ws.list_views()), 1)

        p3 = self.make_page("test:source", title="三", open_view=True, activate=False)
        self.assertTrue(p3.page_registered)
        self.assertTrue(p3.view_opened)
        self.assertFalse(p3.focused)
        self.assertEqual(self.ws.active_view().view_id, view1)
        self.assertEqual(len(self.ws.list_views()), 2)
        self.assertEqual(self.ws.get_page(p3.page_id).title, "三")
        self.assertIsNotNone(p3.view_id)

        p4 = self.make_page("test:source", title="四", open_view=False, activate=True)
        self.assertTrue(p4.ok)
        self.assertFalse(p4.view_opened)
        self.assertEqual(p4.view_id, view1)
        self.assertEqual(self.ws.active_page().page_id, p4.page_id)
        self.assertEqual(len(self.ws.list_views()), 2)

    def test_create_page_target_view_rebinds_without_opening_new_view(self):
        self.add_source("A")
        p1 = self.make_page("test:source", title="一", open_view=True, activate=True)
        view1 = p1.view_id
        p2 = self.make_page("test:source", title="二", open_view=False, activate=False)
        receipt = self.ws.create_page(
            "test:child",
            source_id="A",
            parent_page_id=p1.page_id,
            title="子目标",
            target_view_id=view1,
            activate=True,
        )
        self.assertTrue(receipt.ok)
        self.assertTrue(receipt.page_registered)
        self.assertFalse(receipt.view_opened)
        self.assertTrue(receipt.focused)
        self.assertEqual(receipt.view_id, view1)
        views = self.ws.list_views()
        self.assertEqual(len(views), 1)
        self.assertEqual(views[0].page_id, receipt.page_id)
        self.assertEqual(self.env.canvas.detach_calls[-1], (view1, "page_switched"))
        self.assertEqual(self.env.canvas.attach_calls[-1][1], receipt.page_id)

        bad_target = self.ws.create_page(
            "test:child",
            source_id="A",
            parent_page_id=p1.page_id,
            title="坏目标",
            target_view_id="missing-view",
            activate=True,
        )
        self.assertFalse(bad_target.ok)
        self.assertEqual(bad_target.code, ErrorCode.VIEW_NOT_FOUND.value)
        self.assertFalse(bad_target.page_registered)
        self.assertIsNone(self.ws.get_page(bad_target.page_id) if bad_target.page_id else None)

    def test_rename_page_and_reorder_siblings(self):
        self.add_source("A")
        root = self.make_page("test:source", title="根")
        a = self.make_page("test:child", parent_page_id=root.page_id, title="A")
        b = self.make_page("test:child", parent_page_id=root.page_id, title="B")
        self.assertEqual(
            [p.page_id for p in self.ws.list_pages("A")],
            [root.page_id, a.page_id, b.page_id],
        )
        moved = self.ws.reorder_page(b.page_id, a.page_id, before=True)
        self.assertTrue(moved.ok)
        self.assertEqual(
            [p.page_id for p in self.ws.list_pages("A")],
            [root.page_id, b.page_id, a.page_id],
        )
        self.assertEqual(self.kernel.events(EVENT_WORKSPACE_PAGE_UPDATED)[-1][1]["reason"], "reorder")

        cross_parent = self.ws.reorder_page(a.page_id, root.page_id, before=False)
        self.assertFalse(cross_parent.ok)
        self.assertEqual(cross_parent.code, ErrorCode.INVALID_PARAMS.value)
        top2 = self.make_page("test:source", title="根二")
        root_move = self.ws.reorder_page(root.page_id, top2.page_id, before=True)
        self.assertFalse(root_move.ok)
        self.assertEqual(root_move.code, ErrorCode.PROTECTED_PAGE.value)

        renamed = self.ws.rename_page(a.page_id, "B")
        self.assertTrue(renamed.ok)
        page = self.ws.get_page(a.page_id)
        self.assertEqual(page.title, "B_2")
        self.assertTrue(page.is_custom_title)
        self.assertEqual(self.kernel.events(EVENT_WORKSPACE_PAGE_UPDATED)[-1][1]["reason"], "rename")
        empty = self.ws.rename_page(a.page_id, "   ")
        self.assertFalse(empty.ok)
        self.assertEqual(empty.code, ErrorCode.INVALID_PARAMS.value)
        missing = self.ws.rename_page("nope", "x")
        self.assertEqual(missing.code, ErrorCode.PAGE_NOT_FOUND.value)

    def test_update_page_params_merges_deep_copies_and_publishes(self):
        self.add_source("A")
        created = self.make_page("test:source", source_id="A", title="页面")
        page_id = created.page_id
        incoming = {"nested": {"x": 1}, "extra": 2}
        receipt = self.ws.update_page_params(page_id, incoming)
        self.assertTrue(receipt.ok, receipt.message)
        self.assertEqual(receipt.code, ErrorCode.OK.value)
        self.assertEqual(receipt.page_id, page_id)
        incoming["nested"]["x"] = 99
        page = self.ws.get_page(page_id)
        self.assertEqual(page.provenance["params"]["nested"]["x"], 1)
        self.assertEqual(page.provenance["params"]["extra"], 2)
        event_payload = self.kernel.events(EVENT_WORKSPACE_PAGE_UPDATED)[-1][1]
        self.assertEqual(event_payload["reason"], "params")
        self.assertTrue(event_payload["recompute"])
        self.assertEqual(event_payload["page"].page_id, page_id)
        self.assertEqual(event_payload["page"].provenance["params"]["extra"], 2)

        missing = self.ws.update_page_params("missing", {"a": 1})
        self.assertFalse(missing.ok)
        self.assertEqual(missing.code, ErrorCode.PAGE_NOT_FOUND.value)
        invalid = self.ws.update_page_params(page_id, ["not", "mapping"])
        self.assertFalse(invalid.ok)
        self.assertEqual(invalid.code, ErrorCode.INVALID_PARAMS.value)

    def test_delete_page_protects_root_and_cascades_children(self):
        self.add_source("A")
        root = self.make_page("test:source", title="根", open_view=True, activate=True)
        child = self.make_page("test:child", parent_page_id=root.page_id, title="子", open_view=True, activate=False)
        grand = self.make_page("test:child", parent_page_id=child.page_id, title="孙")
        protected = self.ws.delete_page(root.page_id)
        self.assertFalse(protected.ok)
        self.assertEqual(protected.code, ErrorCode.PROTECTED_PAGE.value)
        self.assertIsNotNone(self.ws.get_page(root.page_id))

        deleted = self.ws.delete_page(child.page_id)
        self.assertTrue(deleted.ok)
        self.assertIsNone(self.ws.get_page(child.page_id))
        self.assertIsNone(self.ws.get_page(grand.page_id))
        remaining_ids = [v.page_id for v in self.ws.list_views()]
        self.assertEqual(remaining_ids, [root.page_id])
        deleted_events = [payload["page_id"] for _, payload in self.kernel.events(EVENT_WORKSPACE_PAGE_DELETED)]
        self.assertEqual(deleted_events, [grand.page_id, child.page_id])
        closed_views = [payload["view_id"] for _, payload in self.kernel.events(EVENT_WORKSPACE_VIEW_CLOSED)]
        self.assertIn(child.view_id, closed_views)
        self.assertEqual(self.ws.active_view().page_id, root.page_id)

        missing = self.ws.delete_page("nope")
        self.assertEqual(missing.code, ErrorCode.PAGE_NOT_FOUND.value)

    def test_delete_protection_honors_provider_flag_and_duplicate_is_deletable(self):
        guarded = SynthPageTypeProvider(
            "test:guarded",
            display_name="受保护页",
            requires_source=True,
            is_protected=True,
        )
        self.env.workspace_instance.deactivate()
        self.env = make_workspace([guarded], canvas=FakeCanvasService())
        self.kernel = self.env.kernel
        self.service = self.env.service
        self.ws = self.env.proxy
        self.add_source("A")
        p1 = self.ws.create_page("test:guarded", source_id="A", title="一", open_view=True, activate=True)
        self.assertTrue(p1.ok)
        # 副本不再继承 root_page 标记，但提供者 is_protected 仍保护它
        copy = self.ws.duplicate_page(p1.page_id, activate=False)
        self.assertTrue(copy.ok)
        blocked = self.ws.delete_page(copy.page_id)
        self.assertEqual(blocked.code, ErrorCode.PROTECTED_PAGE.value)

    def test_duplicate_root_copy_is_deletable_when_provider_not_protected(self):
        self.add_source("A")
        root = self.make_page("test:source", title="根", open_view=True, activate=True)
        copy = self.ws.duplicate_page(root.page_id, activate=False)
        self.assertTrue(copy.ok)
        self.assertIsNone(self.ws.get_page(copy.page_id).provenance.get("root_page"))
        deleted = self.ws.delete_page(copy.page_id)
        self.assertTrue(deleted.ok)

    def test_custom_source_less_page_create_child_delete(self):
        self.add_source("A")
        root_page = self.make_page("test:source", title="源根")
        page = self.ws.create_page("test:free", source_id=None, title="自定义台", open_view=True, activate=True)
        self.assertTrue(page.ok)
        self.assertIsNone(self.ws.get_page(page.page_id).source_id)
        self.assertEqual(self.ws.active_page().page_id, page.page_id)
        self.assertEqual(self.ws.active_source_id(), "A")

        child = self.ws.create_page("test:child", source_id=None, parent_page_id=page.page_id, title="子页")
        # test:child 需要数据源；source-less 父页不能直接挂需要源的子页
        self.assertFalse(child.ok)

        child_free = self.ws.create_page("test:free", source_id=None, parent_page_id=page.page_id, title="自由子页")
        self.assertTrue(child_free.ok)
        self.assertEqual(self.ws.get_page(child_free.page_id).parent_page_id, page.page_id)

        deleted = self.ws.delete_page(page.page_id)
        self.assertTrue(deleted.ok)
        self.assertIsNone(self.ws.get_page(page.page_id))
        self.assertIsNone(self.ws.get_page(child_free.page_id))
        self.assertIsNotNone(self.ws.get_page(root_page.page_id))
        self.assertEqual(self.ws.active_page(), None)
        self.assertEqual(self.ws.active_source_id(), "A")


    def test_activate_attach_and_open_reject_pages_without_registered_provider(self):
        """页型提供者缺失（插件停用且没有占位页型）时三个入口都不得静默成功（§8 第 37 条）。"""
        self.add_source("A")
        page = self.make_page("test:child", source_id="A", title="子页")
        page_plugin = self.env.provider_instance._plugin
        for provider, disposable in zip(self.env.providers, page_plugin.disposables):
            if provider.page_kind == "test:child":
                disposable.release()

        activated = self.ws.activate_page(page.page_id)
        self.assertFalse(activated.ok)
        self.assertEqual(activated.code, ErrorCode.PLUGIN_PROVIDER_MISSING.value)

        empty = self.ws.open_empty_view(activate=False)
        self.assertTrue(empty.ok, empty.message)
        attached = self.ws.attach_page_to_view(empty.view_id, page.page_id)
        self.assertFalse(attached.ok)
        self.assertEqual(attached.code, ErrorCode.PLUGIN_PROVIDER_MISSING.value)

        opened = self.ws.open_page_in_new_view(page.page_id)
        self.assertFalse(opened.ok)
        self.assertEqual(opened.code, ErrorCode.PLUGIN_PROVIDER_MISSING.value)


class WorkspaceViewTests(WorkspaceFixture):
    def test_open_empty_view_grows_past_old_default_until_resource_denial(self):
        first = self.ws.open_empty_view(activate=True)
        self.assertTrue(first.ok)
        self.assertFalse(first.page_registered)
        self.assertTrue(first.view_opened)
        self.assertTrue(first.focused)
        self.assertEqual(tuple(self.ws.list_pages()), ())
        record = self.ws.list_views()[0]
        self.assertEqual(record.view_id, first.view_id)
        self.assertEqual(record.view_state, ViewState.EMPTY)
        self.assertEqual(record.view_state, "empty")
        self.assertIsNone(record.page_id)
        self.assertIsNone(record.source_id)
        self.assertTrue(record.is_focused)
        self.assertEqual(self.kernel.events(EVENT_WORKSPACE_VIEW_OPENED)[-1][1]["view_state"], "empty")

        count = MAX_VIEWS * 3 + 1
        while len(self.ws.list_views()) < count:
            opened = self.ws.open_empty_view(activate=len(self.ws.list_views()) % 2 == 0)
            self.assertTrue(opened.ok, opened.message)
            self.assertTrue(opened.view_opened)
        views = self.ws.list_views()
        self.assertEqual(len(views), count)
        self.assertEqual([v.slot_index for v in views], list(range(count)))
        self.assertEqual(len({v.view_id for v in views}), count)
        self.assertTrue(self.service.health_check())

        before = [(v.view_id, v.page_id, v.source_id) for v in views]
        with mock.patch.object(self.service, "_view_admission", return_value=False) as check:
            overflow = self.ws.open_empty_view(activate=True)
        self.assertEqual(check.call_args.args[0]["operation"], "open_empty")
        self.assertFalse(overflow.ok)
        self.assertEqual(overflow.code, ErrorCode.VIEW_LIMIT.value)
        self.assertIn("内存不足", overflow.message)
        self.assertFalse(overflow.view_opened)
        self.assertFalse(overflow.focused)
        after = [(v.view_id, v.page_id, v.source_id) for v in self.ws.list_views()]
        self.assertEqual(after, before)

    def test_attach_page_to_empty_slot_and_errors(self):
        self.add_source("A")
        page = self.make_page("test:source", title="发布页")
        empty = self.ws.open_empty_view(activate=False)
        self.assertTrue(empty.ok)
        attached = self.ws.attach_page_to_view(empty.view_id, page.page_id, activate=True)
        self.assertTrue(attached.ok)
        self.assertFalse(attached.view_opened)
        self.assertFalse(attached.page_registered)
        self.assertTrue(attached.focused)
        self.assertEqual(attached.view_id, empty.view_id)
        record = self.ws.list_views()[0]
        self.assertEqual(record.view_state, ViewState.BOUND)
        self.assertEqual(record.page_id, page.page_id)
        self.assertEqual(record.source_id, "A")
        self.assertEqual(self.ws.active_page().page_id, page.page_id)
        self.assertEqual(self.env.canvas.attach_calls[-1][:2], (empty.view_id, page.page_id))
        self.assertIn((empty.view_id, True), self.env.canvas.focus_calls)

        attach_count = len(self.env.canvas.attach_calls)
        again = self.ws.attach_page_to_view(empty.view_id, page.page_id, activate=True)
        self.assertTrue(again.ok)
        self.assertEqual(len(self.env.canvas.attach_calls), attach_count)

        bad_view = self.ws.attach_page_to_view("nope", page.page_id)
        self.assertEqual(bad_view.code, ErrorCode.VIEW_NOT_FOUND.value)
        bad_page = self.ws.attach_page_to_view(empty.view_id, "nope")
        self.assertEqual(bad_page.code, ErrorCode.PAGE_NOT_FOUND.value)

    def test_duplicate_page_default_independent_state_and_no_source_page(self):
        self.add_source("A")
        page = self.make_page("test:source", title="原页", params={"tags": ["a"], "nested": {"k": 1}})
        empty = self.ws.open_empty_view(activate=True)
        no_page = self.ws.duplicate_page()
        self.assertFalse(no_page.ok)
        self.assertEqual(no_page.code, ErrorCode.NO_SOURCE_PAGE.value)
        self.ws.attach_page_to_view(empty.view_id, page.page_id, activate=True)

        duplicated = self.ws.duplicate_page()
        self.assertTrue(duplicated.ok, duplicated.message)
        self.assertTrue(duplicated.page_registered)
        self.assertTrue(duplicated.view_opened)
        self.assertTrue(duplicated.focused)
        self.assertNotEqual(duplicated.page_id, page.page_id)
        self.assertIsNotNone(duplicated.view_id)
        original = self.ws.get_page(page.page_id)
        copy = self.ws.get_page(duplicated.page_id)
        self.assertEqual(copy.source_id, original.source_id)
        self.assertEqual(copy.page_kind, original.page_kind)
        self.assertEqual(copy.title, "原页 副本")
        self.assertEqual(copy.provenance["duplicated_from"], original.page_id)
        self.assertNotIn("root_page", copy.provenance)
        self.assertIsNot(copy.provenance["params"], original.provenance["params"])
        self.assertIsNot(copy.provenance["params"]["tags"], original.provenance["params"]["tags"])
        copy.provenance["params"]["tags"].append("b")
        copy.provenance["params"]["nested"]["k"] = 99
        self.assertEqual(original.provenance["params"]["tags"], ["a"])
        self.assertEqual(original.provenance["params"]["nested"], {"k": 1})
        self.assertEqual(self.src.serialize_calls[-1], page.page_id)
        self.assertTrue(self.src.deserialize_calls)
        self.assertEqual(self.ws.active_page().page_id, duplicated.page_id)
        self.assertEqual(len(self.ws.list_views()), 2)

    def test_duplicate_page_resource_denial_keeps_copy_and_precheck_rejects(self):
        self.add_source("A")
        page = self.make_page("test:source", title="原页", open_view=True, activate=True)
        while len(self.ws.list_views()) < MAX_VIEWS:
            self.assertTrue(self.ws.open_empty_view(activate=False).ok)
        pages_before = len(self.ws.list_pages())
        with mock.patch.object(self.service, "_view_admission", return_value=False):
            full = self.ws.duplicate_page(page.page_id)
        self.assertFalse(full.ok)
        self.assertEqual(full.code, ErrorCode.VIEW_LIMIT.value)
        self.assertTrue(full.page_registered)
        self.assertFalse(full.view_opened)
        self.assertFalse(full.focused)
        self.assertIsNotNone(full.page_id)
        self.assertEqual(len(self.ws.list_pages()), pages_before + 1)
        self.assertEqual(len(self.ws.list_views()), MAX_VIEWS)
        self.assertEqual(self.ws.active_page().page_id, page.page_id)

        pages_after_default = len(self.ws.list_pages())
        with mock.patch.object(self.service, "_view_admission", return_value=False):
            rejected = self.ws.duplicate_page(page.page_id, fail_on_view_limit=True)
        self.assertFalse(rejected.ok)
        self.assertEqual(rejected.code, ErrorCode.VIEW_LIMIT.value)
        self.assertFalse(rejected.page_registered)
        self.assertFalse(rejected.view_opened)
        self.assertIsNone(rejected.page_id)
        self.assertEqual(len(self.ws.list_pages()), pages_after_default)

        some_view = [v for v in self.ws.list_views() if v.view_state == ViewState.EMPTY][0]
        self.assertTrue(self.ws.close_view(some_view.view_id).ok)
        opened = self.ws.duplicate_page(page.page_id)
        self.assertTrue(opened.ok)
        self.assertTrue(opened.page_registered)
        self.assertTrue(opened.view_opened)
        self.assertTrue(opened.focused)
        self.assertEqual(len(self.ws.list_views()), MAX_VIEWS)
        self.assertEqual(self.ws.active_page().page_id, opened.page_id)

    def test_duplicate_page_provider_can_duplicate_false_and_missing(self):
        locked = SynthPageTypeProvider("test:locked", requires_source=True, can_duplicate=False)
        self.env.workspace_instance.deactivate()
        self.env = make_workspace([locked], canvas=FakeCanvasService())
        self.kernel = self.env.kernel
        self.service = self.env.service
        self.ws = self.env.proxy
        self.add_source("A")
        page = self.ws.create_page("test:locked", source_id="A", title="锁页")
        self.assertTrue(page.ok)
        rejected = self.ws.duplicate_page(page.page_id)
        self.assertFalse(rejected.ok)
        self.assertEqual(rejected.code, ErrorCode.INVALID_PARAMS.value)
        missing = self.ws.duplicate_page("nope")
        self.assertEqual(missing.code, ErrorCode.PAGE_NOT_FOUND.value)

    def test_open_page_in_new_view_reuse_limit_activate_and_auto_switch(self):
        self.add_source("A")
        self.add_source("B")
        a1 = self.make_page("test:source", source_id="A", title="甲一")
        a2 = self.make_page("test:child", source_id="A", parent_page_id=a1.page_id, title="甲二")
        b1 = self.make_page("test:source", source_id="B", title="乙一")
        opened = self.ws.open_page_in_new_view(a1.page_id, activate=True)
        self.assertTrue(opened.ok)
        self.assertTrue(opened.view_opened)
        self.assertTrue(opened.focused)
        self.assertEqual(self.ws.active_source_id(), "A")
        reused = self.ws.open_page_in_new_view(a1.page_id, activate=True)
        self.assertTrue(reused.ok)
        self.assertFalse(reused.view_opened)
        self.assertFalse(reused.focused)
        self.assertEqual(reused.view_id, opened.view_id)
        self.assertEqual(len(self.ws.list_views()), 1)

        first_view = opened.view_id
        second = self.ws.open_page_in_new_view(a2.page_id, activate=True)
        self.assertTrue(second.view_opened)
        self.assertTrue(second.focused)
        self.assertEqual(self.ws.active_page().page_id, a2.page_id)

        # 跨数据源打开页面：自动切换活动数据源
        across = self.ws.open_page_in_new_view(b1.page_id, activate=True)
        self.assertTrue(across.ok)
        self.assertTrue(across.view_opened)
        self.assertEqual(self.ws.active_source_id(), "B")
        self.assertEqual(self.ws.active_page().page_id, b1.page_id)

        bg = self.ws.open_empty_view(activate=False)
        self.assertTrue(bg.ok)
        while len(self.ws.list_views()) < MAX_VIEWS:
            self.assertTrue(self.ws.open_empty_view(activate=False).ok)
        overflow_page = self.make_page("test:child", source_id="A", parent_page_id=a1.page_id, title="越界")
        with mock.patch.object(self.service, "_view_admission", return_value=False):
            overflow = self.ws.open_page_in_new_view(overflow_page.page_id, activate=True)
        self.assertFalse(overflow.ok)
        self.assertEqual(overflow.code, ErrorCode.VIEW_LIMIT.value)
        self.assertFalse(overflow.view_opened)

        missing = self.ws.open_page_in_new_view("nope")
        self.assertEqual(missing.code, ErrorCode.PAGE_NOT_FOUND.value)
        self.assertEqual(first_view, self.ws.list_views()[0].view_id)

    def test_activate_page_existing_rebind_and_cross_source(self):
        self.add_source("A")
        self.add_source("B")
        a1 = self.make_page("test:source", source_id="A", title="甲一")
        a2 = self.make_page("test:child", source_id="A", parent_page_id=a1.page_id, title="甲二")
        b1 = self.make_page("test:source", source_id="B", title="乙一")
        self.assertTrue(self.ws.open_page_in_new_view(a1.page_id, activate=True).ok)
        first_view = self.ws.active_view().view_id
        activated = self.ws.activate_page(a2.page_id)
        self.assertTrue(activated.ok)
        self.assertFalse(activated.view_opened)
        self.assertTrue(activated.focused)
        self.assertEqual(activated.view_id, first_view)
        self.assertEqual(self.ws.get_page(a1.page_id).page_id, a1.page_id)
        self.assertEqual(self.ws.active_page().page_id, a2.page_id)

        to_b = self.ws.activate_page(b1.page_id)
        self.assertTrue(to_b.ok)
        self.assertEqual(self.ws.active_source_id(), "B")
        self.assertEqual(self.ws.active_page().page_id, b1.page_id)
        self.assertEqual(self.ws.get_page(a1.page_id).source_id, "A")

        back = self.ws.activate_page(a1.page_id)
        self.assertTrue(back.ok)
        self.assertEqual(self.ws.active_source_id(), "A")
        missing = self.ws.activate_page("nope")
        self.assertEqual(missing.code, ErrorCode.PAGE_NOT_FOUND.value)

    def test_close_view_keeps_page_and_focus_fallback(self):
        self.add_source("A")
        p1 = self.make_page("test:source", title="一", open_view=True, activate=True)
        p2 = self.make_page("test:child", parent_page_id=p1.page_id, title="二", open_view=True, activate=True)
        v1, v2 = p1.view_id, p2.view_id
        closed = self.ws.close_view(v2)
        self.assertTrue(closed.ok)
        self.assertEqual(closed.view_id, v2)
        self.assertEqual(closed.code, ErrorCode.OK.value)
        self.assertIsNotNone(self.ws.get_page(p2.page_id))
        self.assertEqual([v.view_id for v in self.ws.list_views()], [v1])
        self.assertEqual(self.ws.active_view().view_id, v1)
        self.assertEqual(self.ws.active_page().page_id, p1.page_id)
        self.assertFalse([e for e in self.kernel.events(EVENT_WORKSPACE_PAGE_DELETED)])
        self.assertEqual(self.env.canvas.detach_calls[-1], (v2, "view_closed"))
        self.assertNotIn(v2, self.env.canvas.attached_views())

        last = self.ws.close_view(v1)
        self.assertTrue(last.ok)
        self.assertEqual(tuple(self.ws.list_views()), ())
        self.assertIsNone(self.ws.active_view())
        self.assertIsNone(self.ws.active_page())
        self.assertIsNotNone(self.ws.get_page(p1.page_id))
        missing = self.ws.close_view("nope")
        self.assertEqual(missing.code, ErrorCode.VIEW_NOT_FOUND.value)

    def test_swap_views_zoom_and_activate_view(self):
        self.add_source("A")
        p1 = self.make_page("test:source", title="一", open_view=True, activate=True)
        p2 = self.make_page("test:child", parent_page_id=p1.page_id, title="二", open_view=True, activate=True)
        p3 = self.make_page("test:child", parent_page_id=p1.page_id, title="三", open_view=True, activate=False)
        v1, v2, v3 = p1.view_id, p2.view_id, p3.view_id
        self.assertEqual([v.view_id for v in self.ws.list_views()], [v1, v2, v3])

        swapped = self.ws.swap_views(v1, v3)
        self.assertTrue(swapped.ok)
        records = self.ws.list_views()
        self.assertEqual([v.view_id for v in records], [v3, v2, v1])
        self.assertEqual([v.slot_index for v in records], [0, 1, 2])
        self.assertTrue(self.ws.swap_views(v1, v1).ok)
        bad = self.ws.swap_views(v1, "nope")
        self.assertEqual(bad.code, ErrorCode.VIEW_NOT_FOUND.value)

        zoom = self.ws.set_view_zoomed(v2, True)
        self.assertTrue(zoom.ok)
        flags = {v.view_id: v.is_zoomed for v in self.ws.list_views()}
        self.assertEqual(flags, {v3: False, v2: True, v1: False})
        moved = self.ws.set_view_zoomed(v1, True)
        self.assertTrue(moved.ok)
        self.assertEqual({v.view_id: v.is_zoomed for v in self.ws.list_views()}, {v3: False, v2: False, v1: True})
        cleared = self.ws.set_view_zoomed(v1, False)
        self.assertTrue(cleared.ok)
        self.assertFalse(any(v.is_zoomed for v in self.ws.list_views()))
        missing = self.ws.set_view_zoomed("nope", True)
        self.assertEqual(missing.code, ErrorCode.VIEW_NOT_FOUND.value)
        empty = self.ws.open_empty_view(activate=False)
        not_open = self.ws.set_view_zoomed(empty.view_id, True)
        self.assertFalse(not_open.ok)
        self.assertEqual(not_open.code, ErrorCode.VIEW_NOT_OPEN.value)

        activated = self.ws.activate_view(v1)
        self.assertTrue(activated.ok)
        self.assertTrue(activated.focused)
        self.assertEqual(self.ws.active_view().view_id, v1)
        self.assertEqual(self.ws.active_page().page_id, p1.page_id)
        self.assertIn((v1, True), self.env.canvas.focus_calls)
        self.assertIn((v2, False), self.env.canvas.focus_calls)
        inactive = self.ws.activate_view(v1)
        self.assertTrue(inactive.ok)
        self.assertFalse(inactive.focused)
        missing_view = self.ws.activate_view("nope")
        self.assertEqual(missing_view.code, ErrorCode.VIEW_NOT_FOUND.value)

    def test_health_check_and_event_topics(self):
        self.add_source("A")
        page = self.make_page("test:source", title="一", open_view=True, activate=True)
        self.assertTrue(self.ws.open_empty_view(activate=True).ok)
        self.assertTrue(self.ws.health_check())
        self.assertTrue(self.ws.rename_page(page.page_id, "一_改名").ok)
        topics = {topic for topic, _ in self.kernel.events()}
        self.assertIn(EVENT_WORKSPACE_SOURCE_CHANGED, topics)
        self.assertIn(EVENT_WORKSPACE_PAGE_CREATED, topics)
        self.assertIn(EVENT_WORKSPACE_PAGE_UPDATED, topics)
        self.assertIn(EVENT_WORKSPACE_VIEW_OPENED, topics)
        self.assertIn(EVENT_WORKSPACE_FOCUS_CHANGED, topics)
        self.assertTrue(self.ws.close_view(page.view_id).ok)
        extra = self.ws.create_page("test:free", title="待删自由页")
        self.assertTrue(extra.ok)
        self.assertTrue(self.ws.delete_page(extra.page_id).ok)
        self.assertTrue(self.ws.health_check())
        topics = {topic for topic, _ in self.kernel.events()}
        self.assertIn(EVENT_WORKSPACE_VIEW_CLOSED, topics)
        self.assertIn(EVENT_WORKSPACE_PAGE_DELETED, topics)


class WorkspaceAdmissionTests(WorkspaceFixture):
    def test_retracting_unfocused_background_pages_preserves_no_focus(self):
        self.add_source("A")
        self.make_page(open_view=True, activate=False)
        self.assertTrue(self.ws.open_empty_view(activate=False).ok)
        before = tuple(self.ws.list_views())
        self.assertFalse(any(v.is_focused for v in before))
        during = self.make_page("test:child", open_view=True, activate=False)
        with mock.patch.object(self.service, "_view_admission", return_value=False):
            failed = self.ws.create_page("test:child", source_id="A", open_view=True, activate=False)
        self.assertEqual(failed.code, "view_limit")
        self.assertTrue(failed.page_registered)
        self.assertTrue(self.ws.close_view(during.view_id).ok)
        for pid in (failed.page_id, during.page_id):
            receipt = self.ws.delete_page(pid)
            self.assertTrue(receipt.ok, receipt.message)
            self.assertFalse(receipt.focused)
            self.assertEqual(tuple(self.ws.list_views()), before)
        for activate in (False, True):
            self.add_source("temporary", activate=activate)
            self.assertTrue(self.ws.unregister_source("temporary").ok)
            self.assertEqual(tuple(self.ws.list_views()), before)
        self.assertIsNone(self.ws.active_page())
        self.assertIsNone(self.service.current_page())
        self.assertFalse(self.kernel.events(EVENT_WORKSPACE_FOCUS_CHANGED))

    @unittest.skipUnless(os.name == "nt", "Windows GlobalMemoryStatusEx")
    def test_memory_query_isolated_from_shared_ctypes_signature(self):
        import ctypes
        from bandscope.builtin.workspace import admission

        # 独立加载器模拟另一模块给同名函数设置了自身的结构体指针签名。
        loader = ctypes.LibraryLoader(ctypes.WinDLL)
        shared = loader.kernel32.GlobalMemoryStatusEx
        shared.argtypes = [ctypes.POINTER(ctypes.c_ubyte)]
        with mock.patch.object(ctypes, "windll", loader):
            available = admission._available_memory_bytes()
        self.assertIsInstance(available, int)
        self.assertGreaterEqual(available, 0)
        self.assertEqual(shared.argtypes, [ctypes.POINTER(ctypes.c_ubyte)])

    def test_memory_render_load_and_surface_cost_change_admission(self):
        from bandscope.builtin.workspace import admission

        self.add_source("A")
        page = self.make_page()
        with mock.patch.object(admission, "_available_memory_bytes", return_value=0) as memory:
            self.assertEqual(self.ws.open_empty_view().code, "view_limit")
            memory.return_value = 192 * 1024 ** 2
            blank = self.ws.open_empty_view()
            self.assertTrue(blank.ok, blank.message)
            with mock.patch.object(self.src, "surface_kind", "3d"):
                self.assertEqual(self.ws.activate_page(page.page_id).code, "view_limit")
            self.assertIsNone(self.ws.list_views()[0].page_id)
            first = self.ws.activate_page(page.page_id)
            self.assertTrue(first.ok, first.message)
            self.assertEqual(first.view_id, blank.view_id)
            for _ in range(5):
                copy = self.ws.duplicate_page(page.page_id)
                self.assertTrue(copy.ok, copy.message)
            denied = self.ws.duplicate_page(page.page_id, fail_on_view_limit=True)
            self.assertEqual(denied.code, "view_limit")
            self.assertFalse(denied.page_registered)
            memory.return_value = 2 * 1024 ** 3
            self.assertTrue(self.ws.duplicate_page(page.page_id, fail_on_view_limit=True).ok)
            self.assertGreater(len(self.ws.list_views()), MAX_VIEWS)
            memory.return_value = 0
            self.assertTrue(self.ws.activate_view(first.view_id).ok)
            self.assertTrue(self.ws.close_view(first.view_id).ok)

    def test_denied_bind_and_switch_do_not_replace_active_view_or_source(self):
        self.add_source("A")
        self.add_source("B")
        first = self.make_page(source_id="A", open_view=True, activate=True)
        other = self.make_page(source_id="B")
        empty = self.ws.open_empty_view(activate=False)
        before = tuple(self.ws.list_views())
        canvas = self.env.canvas
        original = canvas.attached[first.view_id][1]
        with mock.patch.object(self.service, "_view_admission", return_value=False) as guard:
            for receipt in (
                self.ws.attach_page_to_view(empty.view_id, other.page_id),
                self.ws.activate_page(other.page_id),
                self.ws.switch_source("B"),
                self.ws.duplicate_page(first.page_id, open_view=False, activate=True, fail_on_view_limit=True),
            ):
                self.assertFalse(receipt.ok)
                self.assertEqual(receipt.code, "view_limit")
                self.assertFalse(receipt.page_registered or receipt.focused or receipt.view_opened)
            for target in (empty.view_id, first.view_id):
                created = self.ws.create_page("test:source", source_id="A", target_view_id=target, activate=True)
                self.assertEqual(created.code, "view_limit")
                self.assertTrue(created.page_registered)
                self.assertIsNotNone(self.ws.get_page(created.page_id))
            self.assertEqual(guard.call_count, 6)
            self.assertEqual(guard.call_args_list[0].args[0]["view_id"], empty.view_id)
            self.assertTrue(all(c.args[0]["operation"] == "bind_page" for c in guard.call_args_list))
            guard.reset_mock()
            self.assertTrue(self.ws.open_page_in_new_view(first.page_id).ok)
            self.assertTrue(self.ws.attach_page_to_view(empty.view_id, first.page_id).ok)
            guard.assert_not_called()
        self.assertEqual(self.ws.active_source_id(), "A")
        self.assertEqual(self.ws.active_page().page_id, first.page_id)
        self.assertEqual(tuple(self.ws.list_views()), before)
        self.assertIs(canvas.attached[first.view_id][1], original)
        self.assertEqual(canvas.detach_calls, [])

    def test_activating_without_focus_never_evicts_the_first_slot(self):
        self.add_source("A")
        for _ in range(MAX_VIEWS + 2):
            self.assertTrue(self.ws.open_empty_view(activate=False).ok)
        page = self.make_page()
        before = tuple(self.ws.list_views())
        with mock.patch.object(self.service, "_view_admission", return_value=False):
            self.assertEqual(self.ws.activate_page(page.page_id).code, "view_limit")
        self.assertEqual(tuple(self.ws.list_views()), before)
        activated = self.ws.activate_page(page.page_id)
        self.assertTrue(activated.view_opened, activated.message)
        self.assertEqual(tuple(self.ws.list_views())[:-1], before)

    def test_partial_mounts_are_detached_without_open_or_focus_events(self):
        self.add_source("A")
        first = self.make_page(open_view=True, activate=True)
        canvas = self.env.canvas
        attach = canvas.attach_view

        def no_controller(*args):
            attach(*args)
            return None

        cases = (
            mock.patch.object(canvas, "attach_view", side_effect=no_controller),
            mock.patch.object(canvas, "attached_views", return_value=(first.view_id,)),
            mock.patch.object(self.service, "_resolve_canvas", return_value=None),
        )
        for context in cases:
            with context:
                failed = self.ws.duplicate_page(first.page_id)
            self.assertFalse(failed.ok)
            self.assertEqual(failed.code, "surface_unavailable")
            self.assertTrue(failed.page_registered)
            self.assertFalse(failed.view_opened or failed.focused)
            self.assertIsNone(failed.view_id)
            self.assertEqual(canvas.attached_views(), (first.view_id,))
            self.assertEqual(len(self.ws.list_views()), 1)
            self.assertEqual(self.ws.active_page().page_id, first.page_id)
            self.assertEqual(len(self.kernel.events(EVENT_WORKSPACE_VIEW_OPENED)), 1)
            self.assertEqual(len(self.kernel.events(EVENT_WORKSPACE_FOCUS_CHANGED)), 1)
            self.assertTrue(self.service.health_check())

    def test_memory_exhaustion_after_precheck_keeps_registered_page(self):
        self.add_source("A")
        first = self.make_page(open_view=True, activate=True)
        with mock.patch.object(self.service, "_view_admission", return_value=True) as guard, mock.patch.object(
            self.env.canvas, "attach_view", side_effect=MemoryError("合成缓冲分配失败")
        ):
            receipt = self.ws.duplicate_page(first.page_id, fail_on_view_limit=True)
        guard.assert_called_once()
        self.assertEqual(guard.call_args.args[0]["page_id"], first.page_id)
        self.assertFalse(receipt.ok)
        self.assertEqual(receipt.code, "view_limit")
        self.assertTrue(receipt.page_registered)
        self.assertFalse(receipt.view_opened)
        self.assertIsNotNone(self.ws.get_page(receipt.page_id))
        self.assertEqual(self.env.canvas.attached_views(), (first.view_id,))
        self.assertTrue(self.ws.open_page_in_new_view(receipt.page_id).ok)

    def test_failed_rebind_rolls_back_view_state_and_empty_slot(self):
        self.add_source("A")
        first = self.make_page(open_view=True, activate=True)
        empty = self.ws.open_empty_view(activate=False)
        other = self.make_page()
        before = tuple(self.ws.list_views())
        canvas = self.env.canvas
        canvas.attached[first.view_id][1].view_state = {"camera": [1, 2, 3]}
        attach = canvas.attach_view

        def fail_after_registration(view_id, page, parent):
            ctrl = attach(view_id, page, parent)
            if page.page_id == other.page_id:
                raise RuntimeError("合成首帧故障")
            return ctrl

        with mock.patch.object(canvas, "attach_view", side_effect=fail_after_registration):
            for vid in (first.view_id, empty.view_id):
                rejected = self.ws.attach_page_to_view(vid, other.page_id)
                self.assertFalse(rejected.ok)
                self.assertIn("合成首帧故障", rejected.message)
                self.assertEqual(rejected.code, "surface_unavailable")
                self.assertEqual(tuple(self.ws.list_views()), before)
                self.assertEqual(canvas.attached_views(), (first.view_id,))
                self.assertEqual(canvas.attached[first.view_id][0].page_id, first.page_id)
                self.assertEqual(canvas.attached[first.view_id][1].view_state, {"camera": [1, 2, 3]})
        self.assertTrue(self.ws.attach_page_to_view(empty.view_id, other.page_id).ok)
        self.assertTrue(self.service.health_check())

    def test_reactivate_lost_canvas_requires_admission_and_real_remount(self):
        self.add_source("A")
        first = self.make_page(open_view=True, activate=True)
        self.env.canvas.detach_view(first.view_id, reason="render_failed")
        with mock.patch.object(self.service, "_view_admission", return_value=False):
            denied = self.ws.activate_view(first.view_id)
        self.assertEqual(denied.code, "view_limit")
        self.assertFalse(self.env.canvas.attached_views())
        retry = self.ws.open_page_in_new_view(first.page_id)
        self.assertTrue(retry.ok, retry.message)
        self.assertFalse(retry.view_opened)
        self.assertEqual(self.env.canvas.attached_views(), (first.view_id,))
        self.assertEqual(len(self.ws.list_views()), 1)


class WorkspaceAutoTitleTests(WorkspaceFixture):
    def test_create_duplicate_and_group_copy_register_auto_titles(self):
        self.add_source("A")
        root = self.make_page("test:source", title="根")
        self.assertEqual(self.ws.page_auto_title(root.page_id), "根")
        self.assertFalse(self.ws.page_title_overridden(root.page_id))

        duplicated = self.ws.duplicate_page(root.page_id, open_view=False, activate=False)
        self.assertTrue(duplicated.ok, duplicated.message)
        self.assertEqual(self.ws.page_auto_title(duplicated.page_id), "根 副本")
        self.assertFalse(self.ws.page_title_overridden(duplicated.page_id))

        group = self.service.create_group("收藏")
        copied = self.service.copy_page_to_group(root.page_id, group.group_id)
        self.assertIsNotNone(copied)
        self.assertEqual(self.ws.page_auto_title(copied.page_id), "根 副本_2")
        self.assertFalse(self.ws.page_title_overridden(copied.page_id))

    def test_restore_auto_title_dedupes_and_sets_record_and_event(self):
        self.add_source("A")
        root = self.make_page("test:source", title="根")
        child = self.make_page("test:child", parent_page_id=root.page_id, title="子")
        self.assertTrue(self.ws.rename_page(child.page_id, "临时").ok)
        self.assertTrue(self.ws.page_title_overridden(child.page_id))
        self.assertTrue(self.ws.rename_page(root.page_id, "子").ok)
        self.assertEqual(self.ws.get_page(root.page_id).title, "子")

        restored = self.ws.restore_page_auto_title(child.page_id)

        self.assertTrue(restored.ok, restored.message)
        page = self.ws.get_page(child.page_id)
        self.assertEqual(page.title, "子_2")
        self.assertFalse(page.is_custom_title)
        self.assertFalse(self.ws.page_title_overridden(child.page_id))
        self.assertEqual(self.ws.page_auto_title(child.page_id), "子")
        self.assertEqual(self.kernel.events(EVENT_WORKSPACE_PAGE_UPDATED)[-1][1]["reason"], "restore_auto_title")

        again = self.ws.restore_page_auto_title(child.page_id)
        self.assertTrue(again.ok)
        self.assertEqual(self.ws.get_page(child.page_id).title, "子_2")
        self.assertEqual(self.ws.page_auto_title(child.page_id), "子")

    def test_restore_auto_title_unknown_page_falls_back_to_current_title(self):
        self.add_source("A")
        page = self.make_page("test:source", title="原页")
        self.assertTrue(self.ws.rename_page(page.page_id, "改名页").ok)
        self.service._auto_titles.pop(page.page_id, None)

        restored = self.ws.restore_page_auto_title(page.page_id)

        self.assertTrue(restored.ok, restored.message)
        self.assertEqual(self.ws.get_page(page.page_id).title, "改名页")
        self.assertFalse(self.ws.page_title_overridden(page.page_id))
        missing = self.ws.restore_page_auto_title("nope")
        self.assertFalse(missing.ok)
        self.assertEqual(missing.code, ErrorCode.PAGE_NOT_FOUND.value)

    def test_delete_and_unregister_source_clear_title_records(self):
        self.add_source("A")
        root = self.make_page("test:source", title="A根")
        child = self.make_page("test:child", parent_page_id=root.page_id, title="B子")
        self.assertTrue(self.ws.rename_page(child.page_id, "B改").ok)
        self.assertTrue(self.ws.page_title_overridden(child.page_id))

        self.assertTrue(self.ws.delete_page(child.page_id).ok)
        self.assertIsNone(self.ws.page_auto_title(child.page_id))
        self.assertFalse(self.ws.page_title_overridden(child.page_id))
        self.assertEqual(self.ws.page_auto_title(root.page_id), "A根")

        self.assertTrue(self.ws.rename_page(root.page_id, "A改").ok)
        self.assertTrue(self.ws.page_title_overridden(root.page_id))
        self.assertTrue(self.ws.unregister_source("A").ok)
        self.assertIsNone(self.ws.page_auto_title(root.page_id))
        self.assertFalse(self.ws.page_title_overridden(root.page_id))


class WorkspaceMountReentrancyTests(WorkspaceFixture):
    """attach_view 期间重入 update_page_params 不得二次挂载并覆盖待销毁句柄。"""

    def test_update_page_params_during_attach_view_does_not_remount(self):
        self.add_source("A")
        attach_calls = []
        detach_calls = []

        class _FakeGrid:
            def __init__(self):
                self.surfaces = {}

            def set_views(self, entries, active_view_id):
                pass

            def attach_surface(self, view_id, widget):
                if widget is None:
                    self.surfaces.pop(str(view_id), None)
                else:
                    self.surfaces[str(view_id)] = widget

            def set_zoomed(self, zoomed, *, view_id=None):
                pass

            def update(self):
                pass

        fake_grid = _FakeGrid()
        self.service._view_grid = fake_grid

        class _ReentrantCanvas(FakeCanvasService):
            def __init__(self, ws_service):
                super().__init__()
                self._ws_service = ws_service

            def attach_view(self, view_id, page, parent_widget):
                attach_calls.append(str(view_id))
                ctrl = super().attach_view(view_id, page, parent_widget)
                ctrl._widget = mock.Mock()
                if len(attach_calls) == 1:
                    self._ws_service.update_page_params(
                        page.page_id, {"crop_rect": {"x_low": 1, "x_up": 4}}, recompute=False
                    )
                return ctrl

            def detach_view(self, view_id, *, reason=""):
                detach_calls.append((str(view_id), reason))
                return super().detach_view(view_id, reason=reason)

        canvas = _ReentrantCanvas(self.service)
        orig_resolve = self.service._resolve_canvas
        self.service._resolve_canvas = lambda allow_cached=False: canvas
        try:
            receipt = self.ws.create_page(
                "test:child",
                source_id="A",
                title="切片页",
                open_view=True,
                activate=True,
            )
            self.assertTrue(receipt.ok, receipt.message)
            self.assertEqual(attach_calls, [receipt.view_id])
            self.assertEqual(detach_calls, [])
            self.assertIn(receipt.view_id, self.service._controllers)
            self.assertEqual(
                self.service.get_page(receipt.page_id).provenance["params"]["crop_rect"],
                {"x_low": 1, "x_up": 4},
            )
            self.assertTrue(self.ws.close_view(receipt.view_id).ok)
            self.assertEqual(detach_calls, [(receipt.view_id, "view_closed")])
        finally:
            self.service._resolve_canvas = orig_resolve

    def test_closing_view_during_attach_view_detaches_new_controller(self):
        self.add_source("A")
        detach_calls = []

        class _ClosingCanvas(FakeCanvasService):
            def __init__(self, ws_service):
                super().__init__()
                self._ws_service = ws_service

            def attach_view(self, view_id, page, parent_widget):
                ctrl = super().attach_view(view_id, page, parent_widget)
                self._ws_service._views.pop(str(view_id), None)
                return ctrl

            def detach_view(self, view_id, *, reason=""):
                detach_calls.append((str(view_id), reason))
                return super().detach_view(view_id, reason=reason)

        canvas = _ClosingCanvas(self.service)
        orig_resolve = self.service._resolve_canvas
        self.service._resolve_canvas = lambda allow_cached=False: canvas
        try:
            page = self.make_page("test:child", title="短命页")
            self.service._views[page.page_id] = type(
                "_DummyView", (), {"view_id": "v_gone", "page_id": page.page_id, "source_id": "A"}
            )()
            self.service._views["v_gone"] = self.service._views.pop(page.page_id)
            result = self.service._mount_view("v_gone", self.service.get_page(page.page_id))
            self.assertIsNone(result)
            self.assertNotIn("v_gone", self.service._controllers)
            self.assertNotIn("v_gone", self.service._view_widgets)
            self.assertEqual(detach_calls, [("v_gone", "view_closed")])
        finally:
            self.service._resolve_canvas = orig_resolve


if __name__ == "__main__":
    unittest.main()
