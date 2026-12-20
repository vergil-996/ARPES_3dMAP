# -*- coding: utf-8 -*-
"""Phase 6 flow 7: four official external plugins individually/together, chain and lifecycle."""
from __future__ import annotations

import json
import os
import shutil
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("MPLBACKEND", "Agg")

import numpy as np
from PyQt5.QtWidgets import QApplication

from bandscope.contracts.services import (
    CORE_CANVAS,
    CORE_DATA,
    CORE_EXPORT,
    CORE_SHELL,
    CORE_WORKSPACE,
    EXT_AGENT_TOOLS,
    EXT_PAGE_TYPES,
    EXT_SETTINGS_PAGES,
    EXT_UI_SLOTS,
    EXT_VOLUME_DISPLAY_HOOKS,
)
from bandscope.kernel.trial import TrialManager
from tests.integration._parity_flow_support import (
    PLUGIN_IDS,
    REPO_ROOT,
    boot_flow_runtime,
    ensure_app,
    load_source_via_command,
    max_abs_diff,
    page_view,
    process_events,
    show_window,
    synthetic_4d,
    wait_until,
    wait_view_snapshot,
)
from tests.plugins._official_support import build_plugin_package, plugin_version


EXPECTED = {
    "flat_band_opacity": {
        "slots": {"flat_band_opacity:card"},
        "pages": set(),
        "hooks": {"flat_band_opacity.energy_opacity"},
        "settings": set(),
        "tools": {"flat_band_opacity:set_state", "flat_band_opacity:clear"},
        "command": "flat_band_opacity:clear",
        "command_kind": "clear",
    },
    "integral_demo": {
        "slots": {"integral_demo:card"},
        "pages": set(),
        "hooks": set(),
        "settings": set(),
        "tools": {"integral_demo:analyze", "integral_demo:cancel"},
        "command": "integral_demo:cancel",
        "command_kind": "cancel",
    },
    "edc_waterfall": {
        "slots": {"edc_waterfall:create_action"},
        "pages": {"edc_waterfall:waterfall"},
        "hooks": set(),
        "settings": {"edc_waterfall:settings"},
        "tools": {"edc_waterfall:create"},
        "command": "edc_waterfall:create",
        "command_kind": "create",
    },
    "voxel_swarm_intro": {
        "slots": set(),
        "pages": set(),
        "hooks": set(),
        "settings": {"voxel_swarm_intro:settings"},
        "tools": {"voxel_swarm_intro:set_params", "voxel_swarm_intro:clear_overlays"},
        "command": "voxel_swarm_intro:clear_overlays",
        "command_kind": "clear",
    },
}


class Flow7OfficialPluginTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="bandscope-flow7-")
        self.tmp_root = Path(self._tmp.name)
        self._runtimes = []

    def tearDown(self):
        for runtime in self._runtimes:
            try:
                runtime.shutdown()
            except Exception:
                pass
        self._runtimes = []
        process_events(self.app, rounds=5)
        self._tmp.cleanup()

    def boot(self, *, name: str, external_roots=(), show: bool = False):
        runtime, receipt = boot_flow_runtime(
            self.tmp_root, name=name, external_roots=external_roots
        )
        self._runtimes.append(runtime)
        self.assertTrue(receipt.ok, receipt.to_dict())
        self.assertFalse(receipt.safe_mode, receipt.to_dict())
        self.assertTrue(receipt.healthy, receipt.to_dict())
        window = show_window(runtime) if show else None
        return runtime, receipt, window

    def contribution_ids(self, runtime, point: str, *, owner: str | None = None):
        ids = []
        for item in runtime.extensions.contributions(point):
            if owner is not None and str(getattr(item, "owner_plugin_id", "") or "") != owner:
                continue
            for attr in ("item_id", "page_id", "hook_id", "tool_id"):
                value = getattr(item, attr, None)
                if value and str(value) in (
                    *EXPECTED.get(owner, {}).get("slots", ()),
                    *EXPECTED.get(owner, {}).get("pages", ()),
                    *EXPECTED.get(owner, {}).get("hooks", ()),
                    *EXPECTED.get(owner, {}).get("settings", ()),
                    *EXPECTED.get(owner, {}).get("tools", ()),
                ):
                    ids.append(str(value))
                    break
        return ids

    def assert_plugin_contributions(self, runtime, plugin_id: str):
        spec = EXPECTED[plugin_id]
        slots = {
            str(getattr(item, "item_id", "") or "")
            for item in runtime.extensions.contributions(EXT_UI_SLOTS)
        }
        pages = {
            str(getattr(item, "page_kind", "") or "")
            for item in runtime.extensions.contributions(EXT_PAGE_TYPES)
            if not getattr(item, "is_missing_plugin_placeholder", False)
        }
        hooks = {
            str(getattr(item, "hook_id", "") or "")
            for item in runtime.extensions.contributions(EXT_VOLUME_DISPLAY_HOOKS)
        }
        settings = {
            str(getattr(item, "page_id", "") or "")
            for item in runtime.extensions.contributions(EXT_SETTINGS_PAGES)
        }
        tools = {
            str(getattr(item, "tool_id", "") or "")
            for item in runtime.extensions.contributions(EXT_AGENT_TOOLS)
        }
        self.assertTrue(spec["slots"] <= slots, (plugin_id, spec["slots"], slots))
        self.assertTrue(spec["pages"] <= pages, (plugin_id, spec["pages"], pages))
        self.assertTrue(spec["hooks"] <= hooks, (plugin_id, spec["hooks"], hooks))
        self.assertTrue(spec["settings"] <= settings, (plugin_id, spec["settings"], settings))
        self.assertTrue(spec["tools"] <= tools, (plugin_id, spec["tools"], tools))

    # ------------------------------------------------------------------ 7a
    def test_four_official_plugins_individually_and_zero_residue(self):
        for plugin_id in PLUGIN_IDS:
            with self.subTest(plugin_id=plugin_id):
                only_root = self.tmp_root / f"only_{plugin_id}"
                only_root.mkdir(parents=True, exist_ok=True)
                shutil.copytree(
                    REPO_ROOT / "plugins" / plugin_id, only_root / plugin_id
                )
                runtime, _receipt, _window = self.boot(
                    name=f"only_{plugin_id}", external_roots=[only_root]
                )
                for other in PLUGIN_IDS:
                    if other == plugin_id:
                        instance = runtime.active_instance(plugin_id)
                        self.assertIsNotNone(instance)
                        self.assertTrue(instance.active)
                        self.assertEqual(instance.version, plugin_version(plugin_id))
                    else:
                        self.assertIsNone(runtime.active_instance(other))
                self.assert_plugin_contributions(runtime, plugin_id)
                shell = runtime.services.lookup(CORE_SHELL)
                command = shell.execute_command(EXPECTED[plugin_id]["command"])
                self.assertTrue(command.ok, (plugin_id, command))
                runtime.shutdown()
                process_events(self.app, rounds=4)
                self.assertEqual(runtime.extensions.all_records(), ())
                self.assertEqual(runtime.events.subscriber_count(), 0)
                self.assertIsNone(runtime.active_instance(plugin_id))

    # ------------------------------------------------------------------ 7b
    def test_chain_flat_band_transition_slice_integral_waterfall_export(self):
        runtime, _receipt, window = self.boot(
            name="chain", external_roots=[REPO_ROOT / "plugins"], show=True
        )
        for plugin_id in PLUGIN_IDS:
            self.assertIsNotNone(runtime.active_instance(plugin_id), plugin_id)
            self.assert_plugin_contributions(runtime, plugin_id)
        # every external contribution appears exactly once
        slot_items = [
            str(getattr(item, "item_id", "") or "")
            for item in runtime.extensions.contributions(EXT_UI_SLOTS)
        ]
        for item_id in ("flat_band_opacity:card", "integral_demo:card",
                        "edc_waterfall:create_action"):
            self.assertEqual(slot_items.count(item_id), 1, item_id)
        hooks = [
            str(getattr(item, "hook_id", "") or "")
            for item in runtime.extensions.contributions(EXT_VOLUME_DISPLAY_HOOKS)
        ]
        self.assertEqual(hooks.count("flat_band_opacity.energy_opacity"), 1)

        fixture = synthetic_4d(self.tmp_root / "chain_4d.npz")
        # frames with spatially distinct patterns so a frame change triggers a real volume diff
        with np.load(str(fixture["path"]), allow_pickle=True) as archive:
            payload = {key: archive[key] for key in archive.files}
        base = np.asarray(payload["sample"][..., 0])
        payload["sample"] = np.stack(
            [np.roll(base, 2 * t, axis=0) for t in range(4)], axis=3
        ).astype(np.float32)
        np.savez(str(fixture["path"]), **payload)
        fixture["data"] = payload["sample"]
        source_id = load_source_via_command(runtime, fixture["path"], display_name="链式源")
        workspace = runtime.services.lookup(CORE_WORKSPACE)
        data = runtime.services.lookup(CORE_DATA)
        canvas = runtime.services.lookup(CORE_CANVAS)
        export = runtime.services.lookup(CORE_EXPORT)
        shell = runtime.services.lookup(CORE_SHELL)
        home = workspace.active_page()
        home_view = page_view(workspace, home.page_id)
        # first-load voxel intro run must survive the workspace.source_changed event of its own source
        voxel_loader = runtime.active_instance("voxel_swarm_intro").plugin.runtime
        self.assertTrue(
            wait_until(
                lambda: any(
                    summary["kind"] == "intro"
                    and summary["view_id"] == home_view.view_id
                    for summary in voxel_loader.run_summaries()
                ),
                timeout=5.0,
                app=self.app,
            ),
            voxel_loader.run_summaries(),
        )
        snapshot = wait_view_snapshot(canvas, home.page_id, timeout=15.0, app=self.app)[0]
        self.assertIsNotNone(snapshot)
        surface = canvas._views[home_view.view_id].surface

        # 1) flat band opacity hook: command -> page params -> canvas volume multiplier
        flat = runtime.active_instance("flat_band_opacity").plugin.runtime
        state_payload = {
            "enabled": True, "background": 0.2,
            "bands": [{"enabled": True, "center": 0.0, "fwhm": 0.8, "gain": 0.8}],
        }
        applied = shell.execute_command("flat_band_opacity:set_state", **state_payload)
        self.assertTrue(applied.ok, applied)
        if isinstance(applied.result, dict):
            self.assertTrue(applied.result.get("ok"), applied.result)
        expected_multiplier = flat.multiplier_for(
            fixture["E"],
            (float(np.min(fixture["E"])), float(np.max(fixture["E"]))),
            page_id=home.page_id,
            view_id=home_view.view_id,
        )
        self.assertTrue(
            wait_until(
                lambda: (
                    surface.volume_opacity_multiplier is not None
                    and max_abs_diff(surface.volume_opacity_multiplier, expected_multiplier)
                    <= 1e-6
                ),
                timeout=8.0,
                app=self.app,
            ),
            (surface.volume_opacity_multiplier, expected_multiplier),
        )
        actual_multiplier = surface.volume_opacity_multiplier
        self.assertEqual(actual_multiplier.shape, fixture["E"].shape)
        self.assertLessEqual(
            max_abs_diff(actual_multiplier, expected_multiplier),
            1e-6,
            msg=(actual_multiplier.tolist(), expected_multiplier.tolist()),
        )
        self.assertGreater(float(np.max(actual_multiplier)), float(np.min(actual_multiplier)))
        self.assertAlmostEqual(float(actual_multiplier[0]), 0.2, places=3)
        self.assertAlmostEqual(float(actual_multiplier[2]), 1.0, places=3)
        # display-only hook leaves the data untouched
        self.assertLessEqual(max_abs_diff(snapshot.array, fixture["data"][..., 0]), 1e-6)

        # 2) voxel swarm transition runs bound to the 3D view on crop / uncrop
        from bandscope.core.crop_model import CropSelection

        voxel = runtime.active_instance("voxel_swarm_intro").plugin.runtime
        bounds = (
            float(fixture["kx"][0]), float(fixture["kx"][2]),
            float(fixture["ky"][0]), float(fixture["ky"][1]),
            float(fixture["E"][4]), float(fixture["E"][1]),
        )
        crop_selection = CropSelection("3d", ("X", "Y", "E"), bounds)
        updated = workspace.update_page_params(
            home.page_id, {"crop_regions": [crop_selection.to_dict()]}
        )
        self.assertTrue(updated.ok, updated.message)
        wait_view_snapshot(canvas, home.page_id, timeout=10.0, app=self.app)
        self.assertTrue(
            wait_until(
                lambda: any(
                    summary["kind"] == "exit"
                    and summary["view_id"] == home_view.view_id
                    for summary in voxel.run_summaries()
                ),
                timeout=10.0,
                app=self.app,
            ),
            voxel.run_summaries(),
        )
        exit_run = next(
            summary for summary in voxel.run_summaries()
            if summary["kind"] == "exit" and summary["view_id"] == home_view.view_id
        )
        self.assertGreater(exit_run["point_count"], 0)
        self.assertTrue(exit_run["layer_id"])
        restored = workspace.update_page_params(home.page_id, {"crop_regions": []})
        self.assertTrue(restored.ok, restored.message)
        wait_view_snapshot(canvas, home.page_id, timeout=10.0, app=self.app)
        self.assertTrue(
            wait_until(
                lambda: any(
                    summary["kind"] == "enter"
                    and summary["view_id"] == home_view.view_id
                    for summary in voxel.run_summaries()
                ),
                timeout=10.0,
                app=self.app,
            ),
            voxel.run_summaries(),
        )
        enter_run = next(
            summary for summary in voxel.run_summaries()
            if summary["kind"] == "enter" and summary["view_id"] == home_view.view_id
        )
        self.assertGreater(enter_run["point_count"], 0)
        self.assertTrue(enter_run["layer_id"])
        # voxel params command updates and persists the particle settings
        params_cmd = shell.execute_command(
            "voxel_swarm_intro:set_params", params={"points": 2000, "magnet": 3.0}
        )
        self.assertTrue(params_cmd.ok, params_cmd)
        self.assertEqual(int(voxel.params.points), 2000)
        self.assertAlmostEqual(float(voxel.params.magnet), 3.0)

        # 3) axis slice chain: XY/XZ/YZ pages created, final active page is YZ (axis_index 0)
        sliced = shell.execute_command(
            "builtin.slicing:slice_three_directions", source_page_id=home.page_id
        )
        self.assertTrue(sliced.ok, sliced)
        slice_receipts = list(sliced.result or ())
        self.assertEqual(len(slice_receipts), 3)
        slice_pages = [workspace.get_page(r.page_id) for r in slice_receipts]
        self.assertEqual(
            sorted(int(p.provenance["params"]["axis_index"]) for p in slice_pages),
            [0, 1, 2],
        )
        active_slice = workspace.active_page()
        self.assertEqual(active_slice.page_kind, "builtin:axis_integral")
        self.assertEqual(int(active_slice.provenance["params"]["axis_index"]), 0)
        slice_snapshot = wait_view_snapshot(
            canvas, active_slice.page_id, timeout=15.0, app=self.app
        )[0]
        self.assertIsNotNone(slice_snapshot)
        self.assertEqual(
            [axis.role for axis in slice_snapshot.axes[:2]], ["Y", "E"]
        )

        # 4) 2D integral plugin (integral_demo): generic curve page without stealing focus
        pages_before_integral = len(list(workspace.list_pages()))
        integral = runtime.active_instance("integral_demo").plugin.runtime
        submitted = shell.execute_command("integral_demo:analyze", axis="x")
        self.assertTrue(submitted.ok, submitted)
        self.assertTrue(
            wait_until(
                lambda: len(list(workspace.list_pages())) > pages_before_integral,
                timeout=20.0,
                app=self.app,
            )
        )
        integral_pages = [
            page for page in workspace.list_pages()
            if page.page_kind == "builtin:generic_curve"
            and (page.provenance.get("params") or {}).get("plugin_analysis", {}).get("plugin_id") == "integral_demo"
        ]
        self.assertEqual(len(integral_pages), 1)
        integral_page = integral_pages[0]
        self.assertEqual(workspace.active_page().page_id, active_slice.page_id)
        base_curve = integral_page.provenance["params"]["base_curve"]
        expected_curve = np.sum(slice_snapshot.array, axis=1, dtype=np.float64)
        self.assertLessEqual(max_abs_diff(base_curve["y_data"], expected_curve), 1e-5)
        np.testing.assert_allclose(
            base_curve["x_data"], slice_snapshot.axes[1].values, atol=1e-6
        )
        self.assertEqual(integral_page.provenance["params"]["plugin_analysis"]["axis"], "x")

        # 5) EDC waterfall on the same 2D axis slice, values checked against the rendered map
        waterfall = runtime.active_instance("edc_waterfall").plugin.runtime
        created = waterfall.create_waterfall()
        self.assertTrue(created.get("ok"), created)
        waterfall_page = workspace.get_page(created["page_id"])
        self.assertEqual(waterfall_page.page_kind, "edc_waterfall:waterfall")
        params = waterfall_page.provenance["params"]
        k_values = np.asarray(params["k"], dtype=np.float64)
        energy = np.asarray(params["energy"], dtype=np.float64)
        sample_indices = np.asarray(params["sample_indices"], dtype=np.int64)
        raw_curves = np.asarray(params["raw_curves"], dtype=np.float64)
        curves = np.asarray(params["curves"], dtype=np.float64)
        data_ke = np.asarray(slice_snapshot.array, dtype=np.float64).T
        np.testing.assert_allclose(energy, slice_snapshot.axes[1].values, atol=1e-6)
        np.testing.assert_allclose(
            k_values, slice_snapshot.axes[0].values[sample_indices], atol=1e-6
        )
        np.testing.assert_allclose(raw_curves, data_ke[sample_indices, :], atol=1e-5)
        expected_curves = raw_curves / np.max(raw_curves, axis=1, keepdims=True)
        np.testing.assert_allclose(curves, expected_curves, atol=1e-6)
        self.assertGreaterEqual(sample_indices.size, 2)
        self.assertEqual(curves.shape, (sample_indices.size, energy.size))

        # 6) waterfall export: NPZ + JSON reflect the computed page values
        npz_path = self.tmp_root / "waterfall.npz"
        json_path = self.tmp_root / "waterfall.json"
        npz_receipt = export.export_page(waterfall_page.page_id, "npz", str(npz_path))
        self.assertTrue(npz_receipt.ok, npz_receipt.message)
        json_receipt = export.export_page(waterfall_page.page_id, "json", str(json_path))
        self.assertTrue(json_receipt.ok, json_receipt.message)
        with np.load(str(npz_path), allow_pickle=False) as archive:
            self.assertIn("curves", archive.files)
            self.assertIn("raw_curves", archive.files)
            self.assertIn("k", archive.files)
            self.assertIn("energy", archive.files)
            np.testing.assert_allclose(archive["curves"], curves, atol=1e-6)
            np.testing.assert_allclose(archive["raw_curves"], raw_curves, atol=1e-5)
            np.testing.assert_allclose(archive["k"], k_values, atol=1e-6)
            np.testing.assert_allclose(archive["energy"], energy, atol=1e-6)
        exported_json = json.loads(json_path.read_text(encoding="utf-8"))
        self.assertEqual(exported_json.get("page_kind"), "edc_waterfall:waterfall")
        self.assertTrue(exported_json.get("curves") or exported_json.get("data"))
        # unsupported format for waterfall is rejected explicitly
        unsupported = export.export_page(
            waterfall_page.page_id, "png", str(self.tmp_root / "waterfall.png")
        )
        self.assertFalse(unsupported.ok, unsupported)

    # ------------------------------------------------------------------ 7c
    def test_duplicate_disable_enable_uninstall_and_trial_hot_reload_zero_residue(self):
        # build packages once
        dist = self.tmp_root / "dist"
        packages = {
            pid: build_plugin_package(pid, dist, app_version="2.0.0") for pid in PLUGIN_IDS
        }
        runtime, _receipt, window = self.boot(name="lifecycle", show=True)
        manager = runtime.plugin_manager()
        shell = runtime.services.lookup(CORE_SHELL)
        workspace = runtime.services.lookup(CORE_WORKSPACE)
        canvas = runtime.services.lookup(CORE_CANVAS)
        fixture = synthetic_4d(self.tmp_root / "lifecycle_4d.npz")
        load_source_via_command(runtime, fixture["path"], display_name="生命周期源")
        home = workspace.active_page()
        wait_view_snapshot(canvas, home.page_id, timeout=15.0, app=self.app)
        process_events(self.app, rounds=4)
        baseline_subscribers = runtime.events.subscriber_count()
        baseline_pages = len(list(workspace.list_pages()))
        right_cards = window.slot_host("sidebar.right.cards")

        def all_owner_contributions():
            counts = {}
            for point in (
                EXT_UI_SLOTS, EXT_PAGE_TYPES, EXT_VOLUME_DISPLAY_HOOKS,
                EXT_SETTINGS_PAGES, EXT_AGENT_TOOLS,
            ):
                for item in runtime.extensions.contributions(point):
                    owner = str(getattr(item, "owner_plugin_id", "") or "")
                    if owner in PLUGIN_IDS:
                        counts[owner] = counts.get(owner, 0) + 1
            return counts

        # install all four packages
        for pid in PLUGIN_IDS:
            receipt = manager.install_package(packages[pid].path, ui_confirmed=True)
            self.assertTrue(receipt.get("ok"), (pid, receipt))
            process_events(self.app, rounds=3)
            instance = runtime.active_instance(pid)
            self.assertIsNotNone(instance, pid)
            self.assertEqual(instance.version, plugin_version(pid))
            self.assert_plugin_contributions(runtime, pid)
            command = shell.execute_command(EXPECTED[pid]["command"])
            self.assertTrue(command.ok, (pid, command))
        self.assertTrue(
            wait_until(
                lambda: right_cards.entry_visible("flat_band_opacity:card"),
                timeout=5.0,
                app=self.app,
            )
        )
        installed_counts = all_owner_contributions()
        installed_subscribers = runtime.events.subscriber_count()
        self.assertGreater(installed_subscribers, baseline_subscribers)

        # duplicate registration is rejected atomically and does not duplicate anything
        before_tokens = {
            pid: runtime.active_instance(pid).instance_token for pid in PLUGIN_IDS
        }
        duplicate = manager.install_package(
            packages["flat_band_opacity"].path, ui_confirmed=True
        )
        self.assertFalse(duplicate.get("ok"), duplicate)
        self.assertEqual(duplicate.get("code"), "file_exists")
        self.assertEqual(
            runtime.active_instance("flat_band_opacity").instance_token,
            before_tokens["flat_band_opacity"],
        )
        self.assertEqual(all_owner_contributions(), installed_counts)
        self.assertEqual(runtime.events.subscriber_count(), installed_subscribers)
        self.assertEqual(
            sum(
                1 for item in runtime.extensions.contributions(EXT_VOLUME_DISPLAY_HOOKS)
                if getattr(item, "hook_id", "") == "flat_band_opacity.energy_opacity"
            ),
            1,
        )
        command_after_duplicate = shell.execute_command("flat_band_opacity:clear")
        self.assertTrue(command_after_duplicate.ok, command_after_duplicate)

        # disable one plugin: contributions, commands, widgets, listeners and timers are released
        flat_instance = runtime.active_instance("flat_band_opacity")
        flat_runtime = flat_instance.plugin.runtime
        disabled = manager.set_enabled("flat_band_opacity", False, ui_confirmed=True)
        self.assertTrue(disabled.get("ok"), disabled)
        process_events(self.app, rounds=4)
        self.assertIsNone(runtime.active_instance("flat_band_opacity"))
        self.assertTrue(flat_runtime._closed)
        self.assertEqual(tuple(flat_runtime.cards), ())
        timer = getattr(flat_runtime, "_refresh_timer", None)
        self.assertTrue(timer is None or not timer.isActive())
        self.assertFalse(right_cards.entry_visible("flat_band_opacity:card"))
        self.assertFalse(
            shell.execute_command("flat_band_opacity:clear").ok
        )
        remaining_counts = all_owner_contributions()
        self.assertNotIn("flat_band_opacity", remaining_counts)
        self.assertLess(runtime.events.subscriber_count(), installed_subscribers)
        self.assertEqual(len(list(workspace.list_pages())), baseline_pages)
        for widget in QApplication.allWidgets():
            try:
                self.assertNotEqual(type(widget).__name__, "FlatBandCard")
            except RuntimeError:
                continue

        # re-enable restores exactly one set of contributions/listeners/widgets
        reenabled = manager.set_enabled("flat_band_opacity", True, ui_confirmed=True)
        self.assertTrue(reenabled.get("ok"), reenabled)
        process_events(self.app, rounds=4)
        new_instance = runtime.active_instance("flat_band_opacity")
        self.assertIsNotNone(new_instance)
        self.assertNotEqual(new_instance.instance_token, flat_instance.instance_token)
        self.assert_plugin_contributions(runtime, "flat_band_opacity")
        self.assertEqual(all_owner_contributions(), installed_counts)
        self.assertEqual(runtime.events.subscriber_count(), installed_subscribers)
        self.assertTrue(right_cards.entry_visible("flat_band_opacity:card"))
        self.assertTrue(shell.execute_command("flat_band_opacity:clear").ok)
        self.assertEqual(len(list(workspace.list_pages())), baseline_pages)

        # uninstall all four: store entries, contributions, commands, listeners and data dirs are gone
        for pid in PLUGIN_IDS:
            uninstalled = manager.uninstall(pid, ui_confirmed=True)
            self.assertTrue(uninstalled.get("ok"), (pid, uninstalled))
            process_events(self.app, rounds=4)
            self.assertIsNone(runtime.active_instance(pid))
            self.assertFalse(
                any(entry.get("plugin_id") == pid or entry.get("id") == pid
                    for entry in manager.list_installed())
            )
            command = shell.execute_command(EXPECTED[pid]["command"])
            self.assertFalse(command.ok, (pid, command))
            data_root = Path(runtime.data_root)
            self.assertFalse((data_root / "plugin-data" / pid).exists())
            self.assertFalse((data_root / "settings" / f"{pid}.json").exists())
        self.assertEqual(all_owner_contributions(), {})
        self.assertEqual(runtime.events.subscriber_count(), baseline_subscribers)
        self.assertEqual(len(list(workspace.list_pages())), baseline_pages)
        self.assertFalse(right_cards.entry_visible("flat_band_opacity:card"))

        # trial hot reload on an official plugin copy leaves no duplicate after end
        from bandscope.contracts.plugin import PluginOrigin

        trial_runtime, _trial_receipt, _trial_window = self.boot(name="trial")
        trial_baseline_subscribers = trial_runtime.events.subscriber_count()
        trial_manager = TrialManager(trial_runtime, trial_root=self.tmp_root / "trials")
        project_dir = self.tmp_root / "trial_src" / "flat_band_opacity"
        shutil.copytree(REPO_ROOT / "plugins" / "flat_band_opacity", project_dir)
        trial_entry = project_dir / "entry.py"
        trial_entry.write_text(
            trial_entry.read_text(encoding="utf-8") + "\n# flow7 trial\n", encoding="utf-8"
        )
        loaded = trial_manager.load(project_dir)
        self.assertTrue(loaded.ok, loaded)
        trial_instance = trial_runtime.active_instance("flat_band_opacity")
        self.assertIsNotNone(trial_instance)
        self.assertTrue(trial_instance.is_trial)
        self.assertEqual(trial_instance.origin, PluginOrigin.TRIAL)
        trial_shell = trial_runtime.services.lookup(CORE_SHELL)
        self.assert_plugin_contributions(trial_runtime, "flat_band_opacity")
        trial_subscribers = trial_runtime.events.subscriber_count()
        self.assertTrue(trial_shell.execute_command("flat_band_opacity:clear").ok)
        old_runtime = trial_instance.plugin.runtime

        # edit and hot reload: state preserved, old runtime closed, no duplicated contributions
        trial_entry.write_text(
            trial_entry.read_text(encoding="utf-8") + "# reload\n", encoding="utf-8"
        )
        reloaded = trial_manager.reload("flat_band_opacity")
        self.assertTrue(reloaded.ok, reloaded)
        process_events(self.app, rounds=4)
        new_trial = trial_runtime.active_instance("flat_band_opacity")
        self.assertIsNotNone(new_trial)
        self.assertNotEqual(new_trial.instance_token, trial_instance.instance_token)
        self.assertTrue(new_trial.is_trial)
        self.assertTrue(old_runtime._closed)
        self.assertEqual(
            sum(
                1 for item in trial_runtime.extensions.contributions(EXT_VOLUME_DISPLAY_HOOKS)
                if getattr(item, "hook_id", "") == "flat_band_opacity.energy_opacity"
            ),
            1,
        )
        self.assertEqual(trial_runtime.events.subscriber_count(), trial_subscribers)
        self.assertTrue(trial_shell.execute_command("flat_band_opacity:clear").ok)

        ended = trial_manager.end("flat_band_opacity")
        self.assertTrue(ended.ok, ended)
        process_events(self.app, rounds=4)
        self.assertIsNone(trial_runtime.active_instance("flat_band_opacity"))
        remaining_trial = [
            item for item in trial_runtime.extensions.all_records()
            if str(getattr(item, "owner_plugin_id", "") or "") == "flat_band_opacity"
        ]
        self.assertEqual(remaining_trial, [])
        self.assertFalse(trial_shell.execute_command("flat_band_opacity:clear").ok)
        self.assertEqual(
            trial_runtime.events.subscriber_count(), trial_baseline_subscribers
        )


if __name__ == "__main__":
    unittest.main()
