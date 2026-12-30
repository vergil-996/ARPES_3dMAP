"""1C — 跨入口的目标、修订及提交事件。仅宿主装配使用实现类。"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import numpy as np
from PyQt5.QtWidgets import QApplication

from bandscope.builtin.canvas.entry import CanvasPlugin
from bandscope.builtin.crop_selection.entry import CropSelectionPlugin
from bandscope.builtin.data.entry import DataComputePlugin
from bandscope.builtin.display_controls.entry import DisplayControlsPlugin
from bandscope.builtin.local_enhancement.entry import LocalEnhancementPlugin
from bandscope.builtin.shell.entry import ShellPlugin
from bandscope.builtin.slicing.entry import SlicingPlugin
from bandscope.builtin.workspace.entry import WorkspacePlugin
from bandscope.contracts.canvas import PointerEvent3D, RaySegment3D
from bandscope.contracts.plugin import BandScopePlugin
from bandscope.kernel.lifecycle import KernelRuntime


class _Observer(BandScopePlugin):
    def activate(self, ctx):
        self.workspace = ctx.get_service("core.workspace")
        self.shell = ctx.get_service("core.shell")
        self.canvas = ctx.get_service("core.canvas")
        self.crop = ctx.get_service("builtin.crop_selection.service")
        self.enh = ctx.get_service("builtin.local_enhancement.service")
        self.events = []
        self.previews = []
        self.regions = []
        self.params = []
        ctx.subscribe("builtin.crop_selection.committed", self.events.append)
        ctx.subscribe("builtin.crop_selection.preview_changed", self.previews.append)
        ctx.subscribe("builtin.local_enhancement.regions_changed", self.regions.append)
        ctx.subscribe("workspace.page_updated", self.params.append)
        ctx.contribute("ext.page_types", _ChangingProvider())


class _ChangingProvider:
    """页面初始化会回调外部作者，此时用户可能已在父页改参。"""

    page_kind = "lab_targets:child"
    display_name = "Test child"
    requires_source = True

    def create_initial_params(self, args, ctx):
        ctx.get_service("core.workspace").update_page_params(
            args["parent_page_id"], {"child_request": "superseded"}, recompute=False,
        )
        return {}


BOX = [-0.5, 0.5, -1., 1., -2., -1.]
OTHER = [-0.9, -0.2, -1.8, -0.5, -2.8, -2.]


class PublicTargetTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        kernel = KernelRuntime(data_root=root / "kernel", load_external_plugins=False)
        self.addCleanup(kernel.shutdown)
        kernel._register_kernel_services()
        for name, provider in (
            ("shell", ShellPlugin), ("data", DataComputePlugin), ("canvas", CanvasPlugin),
            ("workspace", WorkspacePlugin), ("display_controls", DisplayControlsPlugin),
            ("crop_selection", CropSelectionPlugin), ("local_enhancement", LocalEnhancementPlugin),
            ("slicing", SlicingPlugin),
        ):
            kernel.activate_plugin_object(provider(), plugin_id="builtin." + name, version="2.0.0")
        self.client = _Observer()
        kernel.activate_plugin_object(self.client, plugin_id="lab_targets", version="1.0.0")
        self.ws = self.client.workspace
        self.crop = self.client.crop
        self.enh = self.client.enh
        self.events = self.client.events

        def home(name, active):
            path = root / (name + ".npz")
            np.savez(path, data=np.arange(6 * 6 * 8, dtype=np.float32).reshape(6, 6, 8),
                     kx=[1., .5, .25, 0., -.5, -1.], ky=np.linspace(-2, 2, 6),
                     energy=np.linspace(-3, 0, 8))
            source = self.command("builtin.data.load_source", path=str(path), activate=active, auto_open=False)
            self.assertTrue(source.ok, source)
            result = self.ws.create_page("builtin:home", source_id=source.source_id,
                                         open_view=active, activate=active)
            self.assertTrue(result.ok, result)
            return result

        a, b = home("A", True), home("B", False)
        self.a, self.v, self.b = a.page_id, a.view_id, b.page_id

    def command(self, command_id, **kwargs):
        receipt = self.client.shell.execute_command(command_id, **kwargs)
        self.assertTrue(receipt.ok, receipt)
        return receipt.result

    def add(self, bounds=BOX, page=None):
        result = self.crop.commit_selection_update(page or self.a, op="add", bounds=bounds)
        self.assertTrue(result["ok"], result)
        return result

    def test_cross_entry_revision_and_single_event(self):
        start = self.crop.get_selection_snapshot(self.a)["revision"]
        first = self.add()
        sid, rev = first["selection_id"], first["revision"]
        update = self.command("builtin.crop_selection:update_selection", page_id=self.a, view_id=self.v,
                              selection_id=sid, bounds=OTHER, expected_revision=rev)
        self.assertTrue(update["ok"], update)
        self.assertEqual(self.crop.get_selection_snapshot(self.a)["bounds"], OTHER)
        stale = self.crop.commit_selection_update(self.a, op="update", selection_id=sid,
                                                  bounds=BOX, expected_revision=rev)
        self.assertFalse(stale["ok"], stale)
        self.assertEqual(stale["code"], "revision_conflict")
        self.assertEqual(rev, start + 1)
        self.assertEqual(update["revision"], rev + 1)
        self.assertEqual([e["revision"] for e in self.events], [rev, rev + 1])
        self.assertEqual(self.crop.get_selection_snapshot(self.a)["bounds"], OTHER)
        for command in ("rename_selection", "remove_selection", "activate_selection", "clear_selections"):
            with self.subTest(command=command):
                failed = self.command("builtin.crop_selection:" + command, page_id=self.a,
                                      selection_id=sid, name="old", expected_revision=rev)
                self.assertEqual(failed["code"], "revision_conflict")
        self.assertEqual(len(self.events), 2)
        self.assertEqual(self.command("builtin.crop_selection:list_selections", page_id=self.a)["revision"], rev + 1)

    def test_explicit_bad_parent_does_not_use_focus(self):
        pages = [p.page_id for p in self.ws.list_pages()]
        for command in ("create_axis_slice", "slice_three_directions", "generate_path_slice"):
            for pid in ("missing", ""):
                with self.subTest(command=command, pid=pid):
                    result = self.command("builtin.slicing:" + command, source_page_id=pid)
                    self.assertFalse(result["ok"], result)
                    self.assertEqual([p.page_id for p in self.ws.list_pages()], pages)
                    self.assertEqual(self.ws.active_page().page_id, self.a)
        created = self.command("builtin.slicing:create_axis_slice", axis="XY")
        self.assertTrue(created["ok"], created)
        self.assertEqual(self.ws.get_page(created["page_id"]).parent_page_id, self.a)

    def test_invalid_or_conflicting_target_never_changes_either_page(self):
        for kwargs in (dict(page_id="missing"), dict(view_id="missing"),
                       dict(page_id=self.b, view_id=self.v), dict(page_id=""), dict(view_id="")):
            with self.subTest(kwargs=kwargs):
                self.assertFalse(self.crop.get_selection_snapshot(**kwargs)["ok"])
                self.assertFalse(self.crop.commit_selection_update(op="add", bounds=BOX, **kwargs)["ok"])
                for op in ("add_selection", "clear_selections", "draft_selections", "apply_crop"):
                    result = self.command("builtin.crop_selection:" + op, op="add", bounds=BOX, **kwargs)
                    self.assertFalse(result["ok"], (op, result))
        self.assertFalse(self.enh.set_region_lock("missing", locked=True)["ok"])
        self.assertFalse(self.enh.get_regions_snapshot(self.a)["locked"])
        self.assertEqual(self.events, [])
        self.assertEqual(self.client.regions, [])
        self.assertEqual(len(self.ws.list_pages()), 2)
        self.assertEqual(self.ws.active_page().page_id, self.a)

    def test_background_page_lock_and_selection_no_focus_change(self):
        self.assertTrue(self.enh.create_region_from_selection(self.a, bounds=BOX)["ok"])
        self.assertTrue(self.enh.create_region_from_selection(self.b, bounds=OTHER)["ok"])
        self.assertTrue(self.enh.set_region_lock(self.b, locked=True)["ok"])
        self.assertFalse(self.enh.get_regions_snapshot(self.a)["locked"])
        self.assertTrue(self.enh.get_regions_snapshot(self.b)["locked"])
        self.assertEqual(self.client.regions[-1]["page_id"], self.b)
        self.add(page=self.b)
        self.assertEqual(self.ws.active_page().page_id, self.a)
        self.assertEqual(self.crop.get_selection_snapshot(self.a)["entries"], [])
        self.assertEqual(self.crop.get_selection_snapshot(self.b)["bounds"], BOX)
        self.assertEqual([e["page_id"] for e in self.events], [self.b])

    def test_page_params_revision_target_and_parent_revalidation(self):
        before = self.ws.get_page(self.b)
        revision = before.provenance.get("params_revision", 0)
        self.client.params.clear()
        accepted = self.ws.update_page_params(self.b, {"test_note": "first"},
                                              expected_params_revision=revision, recompute=False)
        self.assertTrue(accepted.ok, accepted)
        conflict = self.ws.update_page_params(self.b, {"test_note": "late"},
                                              expected_params_revision=revision, recompute=False)
        self.assertFalse(conflict.ok)
        self.assertEqual(conflict.code, "revision_conflict")
        current = self.ws.get_page(self.b)
        self.assertEqual(current.state_version, before.state_version)
        self.assertEqual(before.provenance.get("params_revision", 0), revision)
        self.assertIs(before.provenance["params"], current.provenance["params"])
        self.assertEqual(current.provenance["params"]["test_note"], "first")
        self.assertEqual(current.provenance["params_revision"], revision + 1)
        self.assertEqual([(e["page_id"], e["params_revision"]) for e in self.client.params],
                         [(self.b, revision + 1)])
        self.assertNotIn("test_note", self.ws.get_page(self.a).provenance["params"])
        self.assertEqual(self.ws.active_page().page_id, self.a)
        stale = self.ws.create_page("lab_targets:child", source_id=current.source_id,
                                    parent_page_id=self.b, activate=False)
        self.assertFalse(stale.ok, stale)
        self.assertEqual(stale.code, "revision_conflict")
        self.assertEqual(len(self.ws.list_pages()), 2)
        self.assertEqual(self.ws.active_page().page_id, self.a)
        child = self.ws.create_page("builtin:home", parent_page_id=self.b, open_view=False, activate=False)
        self.assertTrue(child.ok, child)
        self.assertEqual(self.ws.get_page(child.page_id).source_id, current.source_id)
        self.assertEqual(self.ws.active_page().page_id, self.a)

    def test_remap_once_rollback_and_error_clear(self):
        self.add()
        initial = self.add(OTHER, page=self.b)
        rev = initial["revision"]
        self.events.clear()
        old = {"X": [1., .5, .25, 0., -.5, -1.], "Y": np.linspace(-2, 2, 6), "E": np.linspace(-3, 0, 8)}
        new = dict(old, X=np.asarray(old["X"]) + .25)
        remap = "builtin.crop_selection:remap_selections"
        restore = "builtin.crop_selection:restore_selections"
        for pages, coords in (([self.b, "missing"], new), ([self.b], {"X": new["X"]})):
            rejected = self.command(remap, page_ids=pages, old_coords=old, new_coords=coords)
            self.assertFalse(rejected["ok"])
            self.assertEqual(self.events, [])
            self.assertEqual(self.crop.get_selection_snapshot(self.b)["bounds"], OTHER)
        result = self.command(remap, page_ids=[self.b, self.b], old_coords=old, new_coords=new)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["remapped"], 1)
        self.assertEqual(result["revisions"], {self.b: rev + 1})
        np.testing.assert_allclose(self.crop.get_selection_snapshot(self.b)["bounds"],
                                   [OTHER[0]+.25, OTHER[1]+.25, *OTHER[2:]])
        self.assertEqual(self.crop.get_selection_snapshot(self.a)["bounds"], BOX)
        self.assertTrue(self.command(restore, snapshot=result["snapshot"])["ok"])
        self.assertEqual(self.crop.get_selection_snapshot(self.b)["bounds"], OTHER)
        repeated = self.command(restore, snapshot=result["snapshot"])
        self.assertEqual(repeated["code"], "revision_conflict")
        cleared = self.command(remap, page_ids=[self.b], old_coords=old, new_coords={}, on_error_clear=True)
        self.assertTrue(cleared["cleared_on_error"])
        self.assertEqual(self.crop.get_selection_snapshot(self.b)["entries"], [])
        self.assertTrue(self.command(restore, snapshot=cleared["snapshot"])["ok"])
        self.assertEqual(self.crop.get_selection_snapshot(self.b)["bounds"], OTHER)
        explicit = self.crop.remap_selections([self.b], {}, {}, clear=True)
        self.assertEqual(explicit["cleared"], 1)
        self.assertEqual([e["op"] for e in self.events], ["remap", "restore", "remap", "restore", "remap"])
        self.assertEqual([e["revision"] for e in self.events], list(range(rev + 1, rev + 6)))
        self.assertEqual({e["page_id"] for e in self.events}, {self.b})
        self.assertEqual(self.ws.active_page().page_id, self.a)

    def test_remap_preserves_gaps_and_rejects_stale_restore(self):
        first = self.add()
        second = self.add(OTHER)
        self.assertTrue(self.crop.commit_selection_update(
            self.a, op="remove", selection_id=first["selection_id"],
        )["ok"])
        clear = self.command("builtin.crop_selection:remap_selections", page_ids=[self.a], clear=True)
        self.assertTrue(self.command("builtin.crop_selection:restore_selections", snapshot=clear["snapshot"])["ok"])
        current = self.crop.get_selection_snapshot(self.a)
        self.assertEqual(current["active_id"], second["selection_id"])
        self.assertEqual(current["bounds"], OTHER)
        self.add()
        failed = self.command("builtin.crop_selection:restore_selections", snapshot=clear["snapshot"])
        self.assertEqual(failed["code"], "revision_conflict")
        self.assertEqual(self.crop.get_selection_snapshot(self.a)["bounds"], BOX)

    def test_draft_and_batch_are_one_commit_each(self):
        draft = "builtin.crop_selection:draft_selections"
        commit = "builtin.crop_selection:commit_draft_selections"
        self.assertTrue(self.command(draft, page_id=self.b, op="add", bounds=OTHER)["ok"])
        before = self.crop.get_selection_snapshot(self.b)
        self.assertFalse(before["entries"])
        self.assertFalse(self.events)
        rejected = self.command("builtin.crop_selection:add_selection", view_id=self.v, page_id=self.a,
                                revision="outdated", batch_bounds=[BOX])
        self.assertEqual(rejected["code"], "revision_conflict")
        self.assertFalse(self.events)
        result = self.command("builtin.crop_selection:add_selection", page_id=self.b, batch_bounds=[BOX, OTHER],
                              expected_revision=before["revision"])
        self.assertTrue(result["ok"], result)
        failed = self.command(commit, page_id=self.b, expected_revision=before["revision"])
        self.assertEqual(failed["code"], "revision_conflict")
        self.assertEqual(len(self.command(draft, page_id=self.b, op="list")["entries"]), 1)
        self.assertTrue(self.command(commit, page_id=self.b, expected_revision=result["revision"])["ok"])
        self.assertEqual(len(self.crop.get_selection_snapshot(self.b)["entries"]), 3)
        self.assertFalse(self.command(draft, page_id=self.b, op="list")["entries"])
        self.assertEqual([e["op"] for e in self.events], ["add", "commit_draft"])
        self.assertEqual(self.ws.active_page().page_id, self.a)

    def test_inactive_selection_and_physical_bounds(self):
        sid = self.add()["selection_id"]
        self.add(OTHER)
        region = self.enh.create_region_from_selection(self.a, selection_id=sid)
        self.assertTrue(region["ok"], region)
        self.assertEqual(region["region"]["source_selection_id"], sid)
        np.testing.assert_allclose(region["region"]["bounds"][:2], [1, 4])
        self.assertEqual(self.crop.get_selection_snapshot(self.a)["bounds"], OTHER)
        self.assertFalse(self.enh.create_region_from_selection(self.a, selection_id=987)["ok"])
        self.assertEqual(len(self.enh.get_regions_snapshot(self.a)["regions"]), 1)

    def test_mapping_update_and_invalid_item_is_atomic(self):
        item = self.enh.create_region_from_selection(self.a, bounds=BOX, name="keep")
        rid = item["region"]["region_id"]
        bounds = {"x": [0., .5], "y": [-.4, .4], "e": [-3., 0.]}
        result = self.enh.batch_update_regions(self.a, [{"region_id": rid, "bounds": bounds}])
        self.assertTrue(result["ok"], result)
        reg = self.enh.get_regions_snapshot(self.a)["regions"][0]
        self.assertEqual(set(reg["physical_bounds"]), set(bounds))
        for axis, pair in bounds.items():
            np.testing.assert_allclose(reg["physical_bounds"][axis], pair, rtol=0, atol=1e-12)
        np.testing.assert_allclose(reg["bounds"], [1, 3, 2, 3, 0, 7])
        np.testing.assert_allclose(reg["volume_bounds"], reg["bounds"])
        failed = self.enh.batch_update_regions(self.a, [{"region_id": rid, "name": "bad", "bounds": {"x": [0]}}])
        self.assertFalse(failed["ok"])
        self.assertEqual(self.enh.get_regions_snapshot(self.a)["regions"][0]["name"], "keep")
        self.assertFalse(self.enh.create_region_from_selection(self.a, bounds=[0.])["ok"])
        self.assertEqual(len(self.enh.get_regions_snapshot(self.a)["regions"]), 1)

    def test_pointer_preview_cancel_commit_and_interleaved_change(self):
        result = self.add()
        sid, rev = result["selection_id"], result["revision"]
        tool = self.client.canvas.active_tool(self.v)

        def drag(phase, x):
            point = (x, 0., -1.5)
            ray = RaySegment3D((0., 0., 0.), (1., 0., 0.), entry_data=point, exit_data=point)
            tool.on_pointer_event(PointerEvent3D(
                self.v, self.a, phase, "left", frozenset(), (x * 100, 0.), ray,
                hit_handle_id=f"crop_selection:selection:{sid}:handle:c",
            ))

        drag("press", 0.)
        drag("move", .1)
        self.assertEqual(self.crop.get_selection_snapshot(self.a)["bounds"], BOX)
        self.assertTrue(self.client.previews)
        drag("cancel", .1)
        self.assertEqual(self.crop.get_selection_snapshot(self.a)["revision"], rev)
        self.assertEqual(len(self.events), 1)
        drag("press", 0.)
        drag("move", .1)
        drag("release", .1)
        self.assertEqual(len(self.events), 2)
        self.assertEqual(self.events[-1]["revision"], rev + 1)
        moved = self.crop.get_selection_snapshot(self.a)["bounds"]
        np.testing.assert_allclose(moved, [-.4, .6, *BOX[2:]])
        drag("press", .1)
        drag("move", .2)
        self.assertTrue(self.crop.commit_selection_update(self.a, op="update", selection_id=sid, bounds=OTHER)["ok"])
        drag("release", .2)
        self.assertEqual(self.crop.get_selection_snapshot(self.a)["bounds"], OTHER)
        self.assertEqual(len(self.events), 3)
        drag("press", .1)
        drag("move", .2)
        self.assertTrue(self.ws.update_page_params(self.a, {"test_change": 1}, recompute=False).ok)
        drag("release", .2)
        self.assertEqual(self.crop.get_selection_snapshot(self.a)["bounds"], OTHER)
        self.assertEqual(len(self.events), 3)
