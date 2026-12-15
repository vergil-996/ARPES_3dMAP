# -*- coding: utf-8 -*-
"""API 7 host tests: versioned bridge, axis-slice receipts, gating and failures.

Every plugin package is built into a temporary directory from synthetic sources;
no user registry, experimental data or installed plugin is used.
"""
from __future__ import annotations

import json
import os
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
from PyQt5.QtWidgets import QApplication

from bandscope.extensions.api import (
    ERROR_INPUT_UNAVAILABLE,
    ERROR_INVALID_PARAMS,
    ERROR_PLUGIN_NOT_LOADED,
    ERROR_STALE_INSTANCE,
    ERROR_UNDECLARED_CAPABILITY,
    PluginHostV6,
    PluginHostV7,
)
from bandscope.extensions.plugin_host import PluginSession
from bandscope.extensions.plugin_manager import PluginManager
from tests.support.plugin_v6 import (
    LEGACY_V5_ID,
    V6_PLUGIN_ID,
    install_legacy_v5,
    install_v6,
)
from tests.support.plugin_v7 import V7_PLUGIN_ID, install_v7

NO_CAP_ID = "tri_axis_no_cap"


class _WorkspaceStub:
    def __init__(self, pages):
        self.page_specs = {spec.page_id: spec for spec in pages}
        self.current_page_id = pages[0].page_id
        self.view_order = []
        self.views = {}
        self.view_open_rejected = []
        self.max_views = 10
        self.view_seq = 0

    def current_spec(self):
        return self.page_specs.get(self.current_page_id)

    def home_spec(self):
        return self.page_specs.get("home-page")

    def page_by_id(self, page_id):
        return self.page_specs.get(str(page_id))

    def set_current(self, page_id):
        self.current_page_id = str(page_id)

    def _add_page(self, spec):
        self.page_specs[spec.page_id] = spec
        return spec

    def add_page_inactive(self, spec):
        return self._add_page(spec)

    def add_page(self, spec):
        return self._add_page(spec)

    def add_result_page(self, spec):
        self._add_page(spec)
        if len(self.view_order) >= self.max_views:
            self.view_open_rejected.append((spec.page_id, "max_views"))
            return None
        view_id = f"view-{self.view_seq}"
        self.view_seq += 1
        self.view_order.append(view_id)
        self.views[view_id] = spec.page_id
        self.current_page_id = spec.page_id
        return view_id


class _SourceSessionStub:
    def __init__(self, session_id, alias, page_ids):
        self.session_id = session_id
        self.alias = alias
        self.page_ids = list(page_ids)


class _SourceManagerStub:
    def __init__(self, pages):
        self.active_id = "src-1"
        self._sessions = {
            "src-1": _SourceSessionStub("src-1", "合成数据", pages),
        }
        self._owners = {page: "src-1" for page in pages}
        self.closing = set()

    def get(self, session_id):
        return self._sessions.get(str(session_id))

    def is_active(self, session_id):
        return str(session_id) == self.active_id

    def is_closing(self, session_id):
        return str(session_id) in self.closing

    def owner_of(self, page_id):
        return self._owners.get(str(page_id))

    def session_for_page(self, page_id):
        owner = self.owner_of(page_id)
        return self.get(owner) if owner else None

    def register_page(self, session_id, page_id):
        self._owners[str(page_id)] = str(session_id)
        session = self._sessions.get(str(session_id))
        if session is not None and page_id not in session.page_ids:
            session.page_ids.append(page_id)

    def add_source(self, session_id, alias, page_ids=()):
        session = _SourceSessionStub(session_id, alias, page_ids)
        self._sessions[str(session_id)] = session
        for page_id in page_ids:
            self._owners[str(page_id)] = str(session_id)
        return session


def _make_page(page_id, title, kind, params=None, scope="full"):
    return SimpleNamespace(
        page_id=page_id,
        title=title,
        page_kind=kind,
        source_page_id="",
        source_title="",
        data_scope_id=scope,
        params=dict(params or {}),
    )


class _PageRenderStub:
    def mount_extension_card(self, plugin_id, title, panel):
        return SimpleNamespace(plugin_id=plugin_id, title=title, panel=panel)

    def remove_extension_card(self, plugin_id):
        pass

    def set_extension_card_visible(self, plugin_id, visible, animate=True):
        pass


def make_v7_stub_window():
    home = _make_page("home-page", "三维主页", "home")
    slice_page = _make_page("slice-page", "二维切片", "axis_integral")
    map_page = _make_page(
        "map-page",
        "二维图页",
        "plugin_map",
        {
            "map": {
                "x": [-1.0, 0.0, 1.0],
                "y": [2.0, 1.0, 0.0, -1.0],
                "data": [
                    [1.0, 2.0, 3.0, 4.0],
                    [5.0, 6.0, 7.0, 8.0],
                    [9.0, 10.0, 11.0, 12.0],
                ],
                "xlabel": "动量 k (1/Å)",
                "ylabel": "能量 E (eV)",
                "value_label": "强度",
                "value_unit": "counts",
                "x_unit": "1/Å",
                "y_unit": "eV",
            }
        },
    )
    workspace = _WorkspaceStub([home, slice_page, map_page])
    source_manager = _SourceManagerStub(["home-page", "slice-page", "map-page"])
    window = SimpleNamespace(
        left_workspace=workspace,
        source_manager=source_manager,
        rotation_angle=12.5,
        clip_ranges={"X": (0, 1)},
        home_slice_info={"axis": 2, "index": 0, "mode": "integral", "range": (0, 1)},
        core=SimpleNamespace(
            raw_data=np.zeros((4, 5, 3, 2), dtype=np.float32),
            coords={
                "X": np.array([0.0, 1.0, 2.0, 3.0]),
                "Y": np.array([10.0, 11.0, 12.0, 13.0, 14.0]),
                "E": np.array([-1.0, 0.0, 1.0]),
            },
            coord_sources={"X": "file", "Y": "file", "E": "file"},
            coord_units={"X": "1/Å", "Y": "1/Å", "E": "eV"},
            quantity_label="强度",
            quantity_unit="counts",
        ),
        force_crop_empty=False,
        current_render_context={
            "view": "2d",
            "data": np.arange(12.0).reshape(3, 4),
            "slice_info": {"axis": 0, "mode": "integral", "range": (0, 2)},
            "coords": {"X": np.array([0.0, 1.0, 2.0]), "Y": np.array([10.0, 20.0, 30.0, 40.0])},
            "plot_axes": {"x_key": "X", "y_key": "Y", "x_label": "kx", "y_label": "ky"},
            "plot_logical_bounds": {"x_low": 0, "x_up": 2, "y_low": 0, "y_up": 3},
        },
        _render_exact_ready=True,
        shared_denoise_version=4,
        timeline_bar=SimpleNamespace(slider_time=SimpleNamespace(value=lambda: 1)),
        _current_delay_text=lambda index: f"{index} fs",
        _session_denoise_generation=lambda owner: 4,
        page_render=_PageRenderStub(),
        settings=None,
        persist_calls=0,
    )
    window._persist_active_page_state = lambda: setattr(
        window, "persist_calls", window.persist_calls + 1
    )
    window._time_interval_params_for_spec = lambda spec: {
        "time_interval": {"axis_key": "delay", "low": 0.0, "up": 0.0}
    }
    window._rotation_angle_for_spec = lambda spec: float(window.rotation_angle)
    window._coords_for_axis = lambda axis_index: np.asarray(
        window.core.coords[{0: "X", 1: "Y", 2: "E"}[int(axis_index)]],
        dtype=np.float64,
    )
    window._seed_control_state_for_spec = lambda spec: None

    def make_page_id():
        return uuid.uuid4().hex

    def unique_title(base):
        titles = {str(spec.title) for spec in workspace.page_specs.values()}
        if base not in titles:
            return base
        index = 2
        while f"{base} ({index})" in titles:
            index += 1
        return f"{base} ({index})"

    def render_context(spec):
        if window.force_crop_empty:
            return {"view": "3d", "crop_empty": True, "data": np.zeros((4, 5, 3))}
        return {
            "view": "3d",
            "data": np.zeros((4, 5, 3), dtype=np.float32),
            "data_bounds": [0, 3, 0, 4, 0, 2],
            "coords": window.core.coords,
        }

    window._make_page_id = make_page_id
    window._make_unique_page_title = unique_title
    window._compute_render_context = render_context
    return window


class HostFacadeV7Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self._temp = tempfile.TemporaryDirectory()
        self.addCleanup(self._temp.cleanup)
        self.root = Path(self._temp.name) / "extensions"
        install_v7(self.root)
        install_v7(
            self.root,
            NO_CAP_ID,
            capabilities=["opacity_multiplier"],
        )
        install_v6(self.root)
        install_legacy_v5(self.root)
        self.manager = PluginManager(root=self.root)
        self.addCleanup(self.manager.shutdown)
        self.manager.startup()
        self.window = make_v7_stub_window()
        self.session = PluginSession(self.window, manager=self.manager)
        self.addCleanup(self.session.shutdown)
        self.record = self.manager.record(V7_PLUGIN_ID)
        self.assertTrue(self.record.ready, self.record.load_error)

    def v7_bridge(self, plugin_id=V7_PLUGIN_ID):
        bridge = self.session.host_for(plugin_id)
        self.assertIsInstance(bridge, PluginHostV7)
        self.assertTrue(self.session._token_is_live(plugin_id, bridge.instance_token))
        return bridge

    def wait_for(self, predicate, timeout=5.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            QApplication.processEvents()
            if predicate():
                return True
            time.sleep(0.005)
        QApplication.processEvents()
        return bool(predicate())

    def test_bridge_is_dispatched_by_api_version(self):
        v7 = self.v7_bridge()
        self.assertIsInstance(v7, PluginHostV6)
        self.assertEqual(v7.api_version, 7)
        self.assertTrue(hasattr(v7, "create_axis_slices"))
        v6 = self.session.host_for(V6_PLUGIN_ID)
        self.assertIsInstance(v6, PluginHostV6)
        self.assertNotIsInstance(v6, PluginHostV7)
        self.assertFalse(hasattr(v6, "create_axis_slices"))
        legacy = self.session.host_for(LEGACY_V5_ID)
        self.assertNotIsInstance(legacy, PluginHostV6)
        self.assertNotIsInstance(legacy, PluginHostV7)
        self.assertFalse(hasattr(legacy, "create_axis_slices"))
        self.assertTrue(hasattr(legacy, "context"))

    def test_create_axis_slices_receipt_structure_and_shared_source(self):
        bridge = self.v7_bridge()
        before_titles = set(self.window.left_workspace.page_specs)
        receipt = bridge.create_axis_slices()
        self.assertTrue(receipt["ok"], receipt)
        self.assertEqual(receipt["status"], "succeeded")
        self.assertEqual(receipt["code"], "")
        self.assertEqual(receipt["plugin_id"], V7_PLUGIN_ID)
        self.assertFalse(receipt["trial"])
        self.assertEqual(receipt["source_page_id"], "home-page")
        self.assertEqual(receipt["registered"], 3)
        self.assertEqual(receipt["completed_planes"], ["xy", "xz", "yz"])
        self.assertEqual(receipt["failed_planes"], [])
        self.assertEqual(
            [item["plane"] for item in receipt["slices"]], ["xy", "xz", "yz"]
        )
        snapshots = []
        for item, axis_index, plane in zip(receipt["slices"], (2, 1, 0), ("XY", "XZ", "YZ")):
            self.assertTrue(item["view_opened"])
            self.assertTrue(item["code"] == "")
            self.assertIn(item["page_id"], self.window.left_workspace.page_specs)
            spec = self.window.left_workspace.page_by_id(item["page_id"])
            self.assertEqual(spec.page_kind, "axis_integral")
            self.assertEqual(spec.title, f"{plane} 切片")
            self.assertEqual(item["title"], spec.title)
            self.assertEqual(spec.params["axis_index"], axis_index)
            snapshots.append(spec.params["source_3d"])
        self.assertEqual(snapshots[0], snapshots[1])
        self.assertEqual(snapshots[1], snapshots[2])
        self.assertEqual(snapshots[0]["rotation_angle"], 12.5)
        self.assertEqual(snapshots[0]["cache_page_id"], "home-page")
        self.assertEqual(snapshots[0]["params"]["clip_ranges"], {"X": (0, 1)})
        self.assertEqual(
            snapshots[0]["params"]["time_interval"],
            {"axis_key": "delay", "low": 0.0, "up": 0.0},
        )
        self.assertEqual(len(self.window.left_workspace.page_specs), len(before_titles) + 3)
        json.dumps(receipt)

    def test_show_false_keeps_current_page_and_views_and_full_views_keep_pages(self):
        bridge = self.v7_bridge()
        workspace = self.window.left_workspace
        workspace.set_current("home-page")
        before_pages = len(workspace.page_specs)
        before_views = list(workspace.view_order)
        receipt = bridge.create_axis_slices(show=False)
        self.assertTrue(receipt["ok"], receipt)
        self.assertEqual(receipt["registered"], 3)
        self.assertTrue(all(item["registered"] for item in receipt["slices"]))
        self.assertTrue(all(not item["view_opened"] for item in receipt["slices"]))
        self.assertEqual(workspace.current_page_id, "home-page")
        self.assertEqual(workspace.view_order, before_views)
        self.assertEqual(len(workspace.page_specs), before_pages + 3)

        workspace.set_current("home-page")
        workspace.max_views = 0
        before_pages = len(workspace.page_specs)
        receipt = bridge.create_axis_slices(show=True)
        self.assertTrue(receipt["ok"], receipt)
        self.assertEqual(receipt["status"], "succeeded")
        self.assertEqual(receipt["registered"], 3)
        self.assertEqual(len(workspace.page_specs), before_pages + 3)
        self.assertEqual(workspace.view_order, before_views)
        for item in receipt["slices"]:
            self.assertFalse(item["view_opened"])
            self.assertEqual(item["code"], "max_views")
            self.assertIn("六个视图", item["message"])
            self.assertIn("页面列表", item["message"])

    def test_non_3d_page_is_rejected_without_creating_pages(self):
        bridge = self.v7_bridge()
        workspace = self.window.left_workspace
        workspace.set_current("slice-page")
        before = len(workspace.page_specs)
        receipt = bridge.create_axis_slices()
        self.assertFalse(receipt["ok"])
        self.assertEqual(receipt["code"], "not_3d_page")
        self.assertEqual(receipt["status"], "rejected")
        self.assertIn("三维图", receipt["message"])
        self.assertEqual(len(workspace.page_specs), before)
        receipt = bridge.create_axis_slices("slice-page")
        self.assertFalse(receipt["ok"])
        self.assertEqual(receipt["code"], "not_3d_page")
        self.assertEqual(len(workspace.page_specs), before)
        self.assertEqual([item["plane"] for item in receipt["failed_planes"]], ["xy", "xz", "yz"])
        self.assertEqual([item["plane"] for item in receipt["slices"]], ["xy", "xz", "yz"])
        self.assertTrue(all(item["code"] == "not_3d_page" for item in receipt["slices"]))
        self.assertTrue(all(not item["registered"] for item in receipt["slices"]))

    def test_non_current_page_and_inactive_source_are_rejected(self):
        bridge = self.v7_bridge()
        workspace = self.window.left_workspace
        before = len(workspace.page_specs)
        workspace.set_current("map-page")
        receipt = bridge.create_axis_slices("home-page", planes=("xy",), show=False)
        self.assertFalse(receipt["ok"])
        self.assertEqual(receipt["status"], "rejected")
        self.assertEqual(receipt["code"], "not_current_page")
        self.assertEqual(
            receipt["message"], "这张图不是当前显示的图。请先切到它，再点这个按钮。"
        )
        self.assertEqual([item["plane"] for item in receipt["failed_planes"]], ["xy"])
        self.assertEqual([item["plane"] for item in receipt["slices"]], ["xy"])
        self.assertEqual(receipt["slices"][0]["code"], "not_current_page")
        self.assertEqual(len(workspace.page_specs), before)

        workspace.set_current("home-page")
        self.window.source_manager.add_source("src-2", "另一份数据", ["other-home"])
        receipt = bridge.create_axis_slices("other-home", planes=("xz",), show=False)
        self.assertFalse(receipt["ok"])
        self.assertEqual(receipt["status"], "rejected")
        self.assertEqual(receipt["code"], "inactive_source")
        self.assertEqual(
            receipt["message"], "这张图属于「另一份数据」，它不是当前数据源。请先切回该数据源。"
        )
        self.assertEqual([item["plane"] for item in receipt["failed_planes"]], ["xz"])
        self.assertEqual(receipt["slices"][0]["code"], "inactive_source")
        self.assertEqual(len(workspace.page_specs), before)

        # 活动源切到第二份数据时，原工作区里的当前页也不再被接受。
        self.window.source_manager.active_id = "src-2"
        self.addCleanup(setattr, self.window.source_manager, "active_id", "src-1")
        receipt = bridge.create_axis_slices(planes=("yz",), show=False)
        self.assertFalse(receipt["ok"])
        self.assertEqual(receipt["code"], "inactive_source")
        self.assertIn("合成数据", receipt["message"])
        self.assertEqual(len(workspace.page_specs), before)

    def test_missing_page_closed_source_and_crop_empty_are_explained(self):
        bridge = self.v7_bridge()
        workspace = self.window.left_workspace
        before = len(workspace.page_specs)
        receipt = bridge.create_axis_slices("missing-page")
        self.assertFalse(receipt["ok"])
        self.assertEqual(receipt["code"], ERROR_INPUT_UNAVAILABLE)
        self.assertEqual(len(workspace.page_specs), before)

        self.window.source_manager.closing.add("src-1")
        receipt = bridge.create_axis_slices("home-page")
        self.assertFalse(receipt["ok"])
        self.assertEqual(receipt["code"], ERROR_INPUT_UNAVAILABLE)
        self.assertIn("关闭", receipt["message"])
        self.window.source_manager.closing.discard("src-1")

        self.window.force_crop_empty = True
        receipt = bridge.create_axis_slices("home-page")
        self.assertFalse(receipt["ok"])
        self.assertEqual(receipt["code"], "crop_empty")
        self.assertIn("裁剪", receipt["message"])
        self.window.force_crop_empty = False
        self.assertEqual(len(workspace.page_specs), before)

    def test_trial_and_sandbox_instances_do_not_register_pages(self):
        bridge = self.v7_bridge()
        workspace = self.window.left_workspace
        workspace.set_current("home-page")
        before_pages = len(workspace.page_specs)
        before_views = list(workspace.view_order)
        receipt = bridge.create_axis_slices(trial=True)
        self.assertTrue(receipt["ok"], receipt)
        self.assertTrue(receipt["trial"])
        self.assertEqual(receipt["registered"], 0)
        self.assertEqual(receipt["completed_planes"], ["xy", "xz", "yz"])
        self.assertTrue(all(not item["registered"] for item in receipt["slices"]))
        self.assertTrue(all(item["page_id"] == "" for item in receipt["slices"]))
        self.assertEqual(len(workspace.page_specs), before_pages)
        self.assertEqual(workspace.view_order, before_views)

        original_origin = self.record.origin
        self.record.origin = "sandbox"
        self.addCleanup(setattr, self.record, "origin", original_origin)
        receipt = bridge.create_axis_slices()
        self.assertTrue(receipt["trial"])
        self.assertEqual(receipt["registered"], 0)
        self.assertEqual(len(workspace.page_specs), before_pages)

    def test_stale_instance_unloaded_plugin_and_missing_capability(self):
        old_bridge = self.v7_bridge()
        old_instance = self.record.instance
        replacement = self.session.replace_instance(V7_PLUGIN_ID, type(old_instance)())
        deadline = time.monotonic() + 3.0
        while replacement.state == "pending" and time.monotonic() < deadline:
            QApplication.processEvents()
            self.session.poll_replacements()
            time.sleep(0.005)
        self.assertEqual(replacement.state, "completed")
        stale_receipt = old_bridge.create_axis_slices()
        self.assertFalse(stale_receipt["ok"])
        self.assertEqual(stale_receipt["status"], "rejected")
        self.assertEqual(stale_receipt["code"], ERROR_STALE_INSTANCE)
        fresh = self.v7_bridge()
        self.assertIsNot(fresh, old_bridge)
        receipt = fresh.create_axis_slices(show=False)
        self.assertTrue(receipt["ok"], receipt)

        missing = self.session.create_axis_slices("no_such_plugin")
        self.assertFalse(missing["ok"])
        self.assertEqual(missing["code"], ERROR_PLUGIN_NOT_LOADED)

        no_cap_bridge = self.session.host_for(NO_CAP_ID)
        self.assertIsInstance(no_cap_bridge, PluginHostV7)
        receipt = no_cap_bridge.create_axis_slices()
        self.assertFalse(receipt["ok"])
        self.assertEqual(receipt["code"], ERROR_UNDECLARED_CAPABILITY)
        self.assertIn("host_axis_slices", receipt["message"])
        self.assertEqual(len(self.window.left_workspace.page_specs), 6)

        self.manager.mark_not_running(V7_PLUGIN_ID, "测试卸载")
        stale_receipt = fresh.create_axis_slices()
        self.assertFalse(stale_receipt["ok"])
        self.assertEqual(stale_receipt["status"], "rejected")
        self.assertEqual(stale_receipt["code"], ERROR_STALE_INSTANCE)
        receipt = self.session.create_axis_slices(V7_PLUGIN_ID)
        self.assertFalse(receipt["ok"])
        self.assertEqual(receipt["code"], ERROR_PLUGIN_NOT_LOADED)

    def test_api6_numeric_action_still_works_on_api7_plugin(self):
        bridge = self.v7_bridge()
        item = bridge.capture_numeric_input("map2d", source_id="src-1", page_id="map-page")
        self.assertEqual(item.kind, "map2d")
        self.assertFalse(item.data.flags.writeable)
        receipt = self.session.run_action(
            f"plugin:{V7_PLUGIN_ID}:echo_map", "src-1", "map-page", {}
        )
        self.assertTrue(receipt["ok"], receipt)
        self.assertEqual(receipt["status"], "succeeded")
        self.assertEqual(receipt["validation"]["shape"], [3, 4])
        self.assertFalse(receipt["result"]["registered"])

    def test_partial_failure_marks_completed_and_missing_planes(self):
        bridge = self.v7_bridge()
        workspace = self.window.left_workspace
        workspace.set_current("home-page")
        before = len(workspace.page_specs)
        self.window.core.coords["Y"] = np.array([], dtype=np.float64)
        receipt = bridge.create_axis_slices(planes=("xy", "xz"))
        self.assertFalse(receipt["ok"])
        self.assertEqual(receipt["status"], "partial")
        self.assertEqual(receipt["completed_planes"], ["xy"])
        self.assertEqual([item["plane"] for item in receipt["failed_planes"]], ["xz"])
        self.assertEqual(receipt["failed_planes"][0]["code"], "slice_failed")
        self.assertIn("XY", receipt["message"])
        self.assertIn("xz", receipt["message"].lower())
        by_plane = {item["plane"]: item for item in receipt["slices"]}
        self.assertTrue(by_plane["xy"]["registered"])
        self.assertFalse(by_plane["xz"]["registered"])
        self.assertEqual(len(workspace.page_specs), before + 1)

        self.window.core.coords["Y"] = np.array([10.0, 11.0, 12.0, 13.0, 14.0])
        workspace.set_current("home-page")
        receipt = bridge.create_axis_slices("home-page", planes=("xz",))
        self.assertTrue(receipt["ok"], receipt)
        self.assertEqual(receipt["completed_planes"], ["xz"])
        self.assertEqual(len(workspace.page_specs), before + 2)

        workspace.set_current("home-page")
        receipt = bridge.create_axis_slices("home-page", planes=("xx",))
        self.assertFalse(receipt["ok"])
        self.assertEqual(receipt["code"], ERROR_INVALID_PARAMS)
        self.assertEqual(len(workspace.page_specs), before + 2)


if __name__ == "__main__":
    unittest.main()
