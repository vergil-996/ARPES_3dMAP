# -*- coding: utf-8 -*-
"""显示底栏区间页面级绑定回归：通用协议、假提供者与真实 HomePageProvider。"""
from __future__ import annotations

import copy
import os
import unittest
from dataclasses import replace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("MPLBACKEND", "Agg")

import numpy as np
from PyQt5 import sip
from PyQt5.QtWidgets import QWidget

from bandscope.builtin.display_controls import entry as display_entry
from bandscope.builtin.display_controls.entry import STATE_SERVICE_ID, DisplayControlsPlugin
from bandscope.builtin.display_controls.home_page import HomePageProvider, _normalize_home_params
from bandscope.contracts.data import AxisSpec
from bandscope.contracts.services import (
    CORE_CANVAS,
    CORE_DATA,
    CORE_WORKSPACE,
    EVENT_WORKSPACE_FOCUS_CHANGED,
    EVENT_WORKSPACE_PAGE_UPDATED,
    EXT_PAGE_TYPES,
    PageRecord,
    WorkspaceReceipt,
)
from bandscope.core.axis_interval import AxisInterval, AxisSpace
from bandscope.core.interval_binding import (
    INTERVAL_KIND_AXIS,
    INTERVAL_KIND_TIME,
    IntervalBinding,
)
from tests.builtin.test_display_controls_support import (
    ensure_app,
    make_harness_kernel,
    process_events,
)


def _axis(role, values, *, label="", unit=""):
    arr = np.asarray(values, dtype=np.float64)
    diffs = np.diff(arr) if arr.size >= 2 else np.asarray([], dtype=np.float64)
    return AxisSpec(
        role=role,
        label=label or role,
        unit=unit,
        values=arr,
        is_monotonic=bool(diffs.size == 0 or np.all(diffs > 0) or np.all(diffs < 0)),
        is_uniform=bool(diffs.size == 0 or np.allclose(diffs, diffs[0])),
    )


def _axes(time_values=None):
    values = np.linspace(0.0, 30.0, 4) if time_values is None else np.asarray(time_values, dtype=np.float64)
    return (
        _axis("X", np.linspace(-1.0, 1.0, 5), label="kx", unit="Å⁻¹"),
        _axis("Y", np.linspace(-2.0, 2.0, 3), label="ky", unit="Å⁻¹"),
        _axis("E", np.linspace(1.5, -1.5, 4), label="E", unit="eV"),
        _axis("T", values, label="Delay", unit="fs"),
    )


def _params(page):
    provenance = getattr(page, "provenance", None)
    if isinstance(provenance, dict):
        params = provenance.get("params")
        if isinstance(params, dict):
            return params
    if hasattr(provenance, "get"):
        params = provenance.get("params")
        if params:
            return dict(params)
    return {}


class _FakeWorkspace:
    def __init__(self):
        self.emit = None
        self.pages = {}
        self.active_page_id = None
        self.active_view_record = None
        self.calls = []

    def add_page(self, page, *, active=False, view_id="view-1"):
        self.pages[page.page_id] = page
        if active:
            self.active_page_id = page.page_id
            self.active_view_record = type(
                "View", (), {"view_id": view_id, "page_id": page.page_id, "source_id": page.source_id}
            )()
        return page

    def active_page(self):
        return self.pages.get(self.active_page_id)

    def get_page(self, page_id):
        return self.pages.get(str(page_id))

    def active_view(self):
        return self.active_view_record

    def list_views(self):
        return (self.active_view_record,) if self.active_view_record is not None else ()

    def _store(self, page_id, params):
        page = self.pages.get(page_id)
        if page is None:
            return None
        provenance = copy.deepcopy(dict(page.provenance or {}))
        existing = dict(provenance.get("params") or {})
        existing.update(copy.deepcopy(dict(params)))
        provenance["params"] = existing
        updated = replace(page, provenance=provenance)
        self.pages[page_id] = updated
        return updated

    def update_page_params(self, page_id, params, *, recompute=True):
        self.calls.append(
            {"page_id": str(page_id), "params": copy.deepcopy(dict(params)), "recompute": bool(recompute)}
        )
        updated = self._store(str(page_id), params)
        if updated is None:
            return WorkspaceReceipt(False, "page_not_found", "missing", page_id=str(page_id))
        if callable(self.emit):
            self.emit(
                EVENT_WORKSPACE_PAGE_UPDATED,
                {
                    "page_id": updated.page_id,
                    "source_id": updated.source_id,
                    "reason": "params",
                    "recompute": bool(recompute),
                    "page": updated,
                    "params": copy.deepcopy(dict(params)),
                },
            )
        return WorkspaceReceipt(True, "ok", "ok", page_id=updated.page_id, source_id=updated.source_id)

    def update_external(self, page_id, params, *, recompute=False):
        updated = self._store(str(page_id), params)
        if updated is not None and callable(self.emit):
            self.emit(
                EVENT_WORKSPACE_PAGE_UPDATED,
                {
                    "page_id": updated.page_id,
                    "source_id": updated.source_id,
                    "reason": "params",
                    "recompute": bool(recompute),
                    "page": updated,
                    "params": copy.deepcopy(dict(params)),
                },
            )
        return updated

    def focus(self, page_id, view_id="view-1"):
        page = self.pages.get(str(page_id))
        self.active_page_id = page.page_id if page is not None else None
        if page is not None:
            self.active_view_record = type(
                "View", (), {"view_id": view_id, "page_id": page.page_id, "source_id": page.source_id}
            )()
        if callable(self.emit):
            self.emit(
                EVENT_WORKSPACE_FOCUS_CHANGED,
                {
                    "view_id": view_id if page is not None else None,
                    "page_id": page.page_id if page is not None else None,
                    "source_id": page.source_id if page is not None else None,
                },
            )
        return page


class _FakeData:
    def __init__(self, axes_map=None):
        self.axes_map = dict(axes_map or {})
        self.calls = []

    def list_axes(self, source_id):
        self.calls.append(str(source_id))
        value = self.axes_map.get(str(source_id))
        if isinstance(value, Exception):
            raise value
        if value is None:
            raise KeyError(str(source_id))
        return value


class _FakeCanvas:
    def __init__(self):
        self.refreshed = []

    def refresh_view(self, view_id):
        self.refreshed.append(str(view_id))


class _FakeProvider:
    def __init__(self, page_kind="test:demo"):
        self.page_kind = page_kind
        self.calls = []
        self.editable = True
        self.none_kinds = set()
        self.error = False

    def interval_binding(self, page, axes, *, kind):
        self.calls.append(
            (str(page.page_id), str(kind), tuple(str(getattr(axis, "role", "")) for axis in axes))
        )
        if self.error:
            raise RuntimeError("provider failure")
        if kind in self.none_kinds:
            return None
        params = _params(page)
        if kind == INTERVAL_KIND_TIME:
            space = AxisSpace("delay", np.linspace(0.0, 30.0, 4), label="延迟", unit="fs", source="file")
            raw = params.get("demo_time")
            interval = AxisInterval.from_dict(dict(raw), default_axis_key="delay") if isinstance(raw, dict) else None
            if interval is None:
                interval = space.as_interval()
            interval.set_bounds(space.minimum, space.maximum)

            def write(new_interval, _space=space):
                return {"demo_time": new_interval.as_dict()}

            return IntervalBinding(kind, space, interval, bool(self.editable), write)
        if kind == INTERVAL_KIND_AXIS:
            space = AxisSpace("X", np.linspace(-1.0, 1.0, 5), label="kx", unit="Å⁻¹", source="file")
            raw = params.get("demo_axis")
            interval = AxisInterval.from_dict(dict(raw), default_axis_key="X") if isinstance(raw, dict) else None
            if interval is None:
                interval = space.as_interval()
            interval.set_bounds(space.minimum, space.maximum)

            def write(new_interval, _space=space):
                return {"demo_axis": new_interval.as_dict()}

            return IntervalBinding(kind, space, interval, bool(self.editable), write)
        return None


class _PlainProvider:
    """未实现 ``interval_binding`` 可选协议的页型提供者（插件页型的默认形态）。"""

    def __init__(self, page_kind="test:plain"):
        self.page_kind = page_kind


class _BackendPlugin:
    def __init__(self, workspace, data, canvas, providers):
        self.workspace = workspace
        self.data = data
        self.canvas = canvas
        self.providers = list(providers)

    def activate(self, ctx):
        self.workspace.emit = ctx.publish
        ctx.register_service(CORE_WORKSPACE, self.workspace, version="2.0")
        ctx.register_service(CORE_DATA, self.data, version="2.0")
        ctx.register_service(CORE_CANVAS, self.canvas, version="2.0")
        for provider in self.providers:
            ctx.contribute(EXT_PAGE_TYPES, provider)

    def deactivate(self):
        return None


class _BindingCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def setUp(self):
        self.kernel = make_harness_kernel()
        self.workspace = _FakeWorkspace()
        self.data = _FakeData({"src-1": _axes(), "src-home": _axes(np.linspace(0.0, 60.0, 4))})
        self.canvas = _FakeCanvas()
        self.provider = _FakeProvider("test:demo")
        self.provider2 = _FakeProvider("test:none")
        self.provider2.none_kinds = {"time", "axis"}
        self.provider_plain = _PlainProvider("test:plain")
        self.backend = _BackendPlugin(
            self.workspace, self.data, self.canvas,
            (self.provider, self.provider2, self.provider_plain),
        )
        self.kernel.activate(self.backend, plugin_id="test.backend", version="2.0.0")
        self.controls_instance = self.kernel.activate(
            DisplayControlsPlugin(),
            plugin_id="builtin.display_controls",
            version="2.0.0",
        )
        self.ctx = self.controls_instance.context
        self.state = self.kernel.service(STATE_SERVICE_ID)
        self.parent = QWidget()

    def tearDown(self):
        try:
            self.parent.close()
            self.parent.deleteLater()
            process_events(self.app)
            self.kernel.shutdown()
        finally:
            process_events(self.app)

    def _page(self, page_id="page-1", *, kind="test:demo", source_id="src-1", params=None):
        return PageRecord(
            page_id=page_id,
            source_id=source_id,
            parent_page_id=None,
            page_kind=kind,
            owner_plugin_id="test.provider",
            title=page_id,
            provenance={"params": dict(params or {})},
        )

    def _make_timeline(self):
        return display_entry.create_timeline_bar(self.parent, self.ctx)

    def _make_axis_bar(self):
        return display_entry.create_axis_interval_bar(self.parent, self.ctx)


class IntervalBindingProtocolTests(unittest.TestCase):
    def test_binding_is_frozen_and_lists_only_valid_kinds(self):
        from dataclasses import FrozenInstanceError

        space = AxisSpace("X", np.linspace(-1.0, 1.0, 5))
        interval = space.as_interval(low=-0.5, up=0.5)
        binding = IntervalBinding(
            INTERVAL_KIND_AXIS, space, interval, True, lambda value: {"low": value.low}
        )
        self.assertEqual(binding.kind, "axis")
        self.assertEqual(INTERVAL_KIND_TIME, "time")
        self.assertEqual(binding.write(interval), {"low": -0.5})
        with self.assertRaises(FrozenInstanceError):
            binding.editable = False

    def test_home_provider_time_reads_and_writes_mutually_exclusive_params(self):
        provider = HomePageProvider()
        axes = _axes()
        page = PageRecord(
            page_id="h1", source_id="s", parent_page_id=None, page_kind="builtin:home",
            owner_plugin_id="builtin.display_controls", title="home",
            provenance={"params": {"frame_index": 2}},
        )
        binding = provider.interval_binding(page, axes, kind="time")
        self.assertIsNotNone(binding)
        self.assertEqual(binding.kind, "time")
        self.assertEqual(binding.space.key, "delay")
        self.assertAlmostEqual(binding.interval.low, 20.0)
        self.assertAlmostEqual(binding.interval.up, 20.0)
        self.assertTrue(binding.interval.locked)
        self.assertTrue(binding.editable)

        single = binding.write(binding.interval)
        self.assertEqual(single["frame_index"], 2)
        self.assertIsNone(single["time_range"])
        _normalize_home_params(single)

        ranged_page = PageRecord(
            page_id="h2", source_id="s", parent_page_id=None, page_kind="builtin:home",
            owner_plugin_id="builtin.display_controls", title="home",
            provenance={"params": {"time_range": [1, 3]}},
        )
        ranged = provider.interval_binding(ranged_page, axes, kind="time")
        self.assertIsNotNone(ranged)
        self.assertAlmostEqual(ranged.interval.low, 10.0)
        self.assertAlmostEqual(ranged.interval.up, 30.0)
        self.assertFalse(ranged.interval.locked)
        mapping = ranged.write(ranged.interval)
        self.assertIsNone(mapping["frame_index"])
        self.assertEqual(mapping["time_range"], [1, 3])
        _normalize_home_params(mapping)
        single_mapping = ranged.write(ranged.space.as_interval(low=20.0, up=20.0, locked=True))
        self.assertEqual(single_mapping["frame_index"], 2)
        self.assertIsNone(single_mapping["time_range"])
        self.assertIsNone(provider.interval_binding(page, axes[:3], kind="time"))

    def test_home_provider_axis_requires_single_layer_slice(self):
        provider = HomePageProvider()
        axes = _axes()

        def page_with(params):
            return PageRecord(
                page_id="h3", source_id="s", parent_page_id=None, page_kind="builtin:home",
                owner_plugin_id="builtin.display_controls", title="home",
                provenance={"params": dict(params)},
            )

        self.assertIsNone(provider.interval_binding(page_with({"frame_index": 0}), axes, kind="axis"))
        self.assertIsNone(
            provider.interval_binding(
                page_with({"crop_bounds": [0, 4, 0, 2, 0, 3]}), axes, kind="axis"
            )
        )

        slice_binding = provider.interval_binding(
            page_with({"slice_info": {"axis": 2, "index": 1}}), axes, kind="axis"
        )
        self.assertIsNotNone(slice_binding)
        self.assertEqual(slice_binding.space.key, "E")
        self.assertAlmostEqual(slice_binding.interval.low, 0.5)
        self.assertAlmostEqual(slice_binding.interval.up, 0.5)
        self.assertTrue(slice_binding.interval.locked)
        moved = slice_binding.write(
            AxisInterval(slice_binding.space.minimum, slice_binding.space.maximum,
                         low=-1.5, up=-1.5, locked=True, axis_key="E")
        )
        self.assertEqual(moved["slice_info"]["axis"], 2)
        self.assertEqual(moved["slice_info"]["index"], 3)
        self.assertEqual(moved["axis_interval"]["axis_key"], "E")

        crop_page = page_with({"crop_bounds": [0, 4, 0, 2, 1, 1]})
        crop_binding = provider.interval_binding(crop_page, axes, kind="axis")
        self.assertIsNotNone(crop_binding)
        self.assertEqual(crop_binding.space.key, "E")
        self.assertAlmostEqual(crop_binding.interval.low, 0.5)
        crop_write = crop_binding.write(
            AxisInterval(crop_binding.space.minimum, crop_binding.space.maximum,
                         low=1.5, up=1.5, locked=True, axis_key="E")
        )
        self.assertEqual(crop_write["crop_bounds"], [0, 4, 0, 2, 0, 0])

        ranged_interval = AxisInterval(
            slice_binding.space.minimum, slice_binding.space.maximum,
            low=-1.0, up=0.5, locked=False, axis_key="E",
        )
        ranged_params = slice_binding.write(ranged_interval)
        reread_page = page_with(ranged_params)
        reread = provider.interval_binding(reread_page, axes, kind="axis")
        self.assertAlmostEqual(reread.interval.low, -1.0)
        self.assertAlmostEqual(reread.interval.up, 0.5)
        self.assertFalse(reread.interval.locked)


class DisplayControlsIntervalBinderTests(_BindingCase):
    def test_factories_register_bars_and_generic_provider_binds_both_kinds(self):
        page = self._page(
            params={
                "demo_time": AxisInterval(0.0, 30.0, low=5.0, up=20.0, locked=False, axis_key="delay").as_dict(),
                "demo_axis": AxisInterval(-1.0, 1.0, low=-0.5, up=0.5, locked=False, axis_key="X").as_dict(),
            }
        )
        self.workspace.add_page(page, active=True)

        timeline = self._make_timeline()
        self.assertEqual(tuple(self.state.registered_bars("time")), (timeline,))
        self.assertEqual(timeline._page_id, "page-1")
        self.assertIsNotNone(timeline.interval)
        self.assertAlmostEqual(timeline.interval.low, 5.0)
        self.assertAlmostEqual(timeline.interval.up, 20.0)
        self.assertTrue(timeline.time_interval_control.isEnabled())
        self.assertFalse(timeline.bar.timeline_group.isHidden())
        self.assertIn(("page-1", "time", ("X", "Y", "E", "T")), self.provider.calls)

        bar = self._make_axis_bar()
        self.assertEqual(tuple(self.state.registered_bars("axis")), (bar,))
        self.assertEqual(bar._page_id, "page-1")
        self.assertIsNotNone(bar.interval)
        self.assertAlmostEqual(bar.interval.low, -0.5)
        self.assertAlmostEqual(bar.interval.up, 0.5)
        self.assertTrue(bar.interval_control.isEnabled())
        self.assertIn(("page-1", "axis", ("X", "Y", "E", "T")), self.provider.calls)

        sip.delete(bar)
        process_events(self.app)
        self.assertEqual(tuple(self.state.registered_bars("axis")), ())

    def test_preview_writes_params_and_refreshes_commit_recomputes_without_reentry(self):
        page = self._page(
            params={
                "demo_axis": AxisInterval(-1.0, 1.0, low=-0.5, up=0.5, locked=False, axis_key="X").as_dict(),
            }
        )
        self.workspace.add_page(page, active=True)
        bar = self._make_axis_bar()
        self.workspace.calls.clear()
        self.canvas.refreshed.clear()
        self.provider.calls.clear()

        bar.interval.set_low(-0.25)
        bar.interval.set_up(0.25)
        bar.interval_changed.emit()
        self.assertEqual(len(self.workspace.calls), 1)
        call = self.workspace.calls[-1]
        self.assertFalse(call["recompute"])
        self.assertAlmostEqual(call["params"]["demo_axis"]["low"], -0.25)
        self.assertAlmostEqual(call["params"]["demo_axis"]["up"], 0.25)
        self.assertEqual(self.canvas.refreshed, ["view-1"])
        # 自己触发的 page_updated 必须被防重入标记挡住，不能回灌底栏。
        self.assertEqual(self.provider.calls, [])

        self.workspace.calls.clear()
        self.canvas.refreshed.clear()
        bar.interval_committed.emit()
        self.assertEqual(len(self.workspace.calls), 1)
        self.assertTrue(self.workspace.calls[-1]["recompute"])
        self.assertEqual(self.canvas.refreshed, [])
        self.assertEqual(self.provider.calls, [])

    def test_timeline_frame_change_previews_once_and_dedupes_interval_signal(self):
        page = self._page(
            params={
                "demo_time": AxisInterval(0.0, 30.0, low=5.0, up=20.0, locked=False, axis_key="delay").as_dict(),
            }
        )
        self.workspace.add_page(page, active=True)
        timeline = self._make_timeline()
        self.workspace.calls.clear()
        self.canvas.refreshed.clear()
        self.provider.calls.clear()

        timeline.slider_time.setValue(2)
        binder_calls = [call for call in self.workspace.calls if "demo_time" in call["params"]]
        self.assertEqual(len(binder_calls), 1)
        call = binder_calls[-1]
        self.assertFalse(call["recompute"])
        self.assertAlmostEqual(call["params"]["demo_time"]["low"], 20.0)
        self.assertAlmostEqual(call["params"]["demo_time"]["up"], 20.0)
        self.assertTrue(call["params"]["demo_time"]["locked"])
        self.assertIn("view-1", self.canvas.refreshed)
        self.assertEqual(self.provider.calls, [])

    def test_external_page_update_rebinds_but_internal_state_write_does_not(self):
        page = self._page(
            params={
                "demo_time": AxisInterval(0.0, 30.0, low=5.0, up=20.0, locked=False, axis_key="delay").as_dict(),
            }
        )
        self.workspace.add_page(page, active=True)
        timeline = self._make_timeline()
        self.provider.calls.clear()

        new_interval = AxisInterval(0.0, 30.0, low=10.0, up=25.0, locked=False, axis_key="delay")
        self.workspace.update_external("page-1", {"demo_time": new_interval.as_dict()})
        self.assertEqual([(call[0], call[1]) for call in self.provider.calls], [("page-1", "time")])
        self.assertAlmostEqual(timeline.interval.low, 10.0)
        self.assertAlmostEqual(timeline.interval.up, 25.0)

        self.provider.calls.clear()
        self.state.remember_interval(
            "page-1", "time", timeline.space, timeline.interval
        )
        self.assertEqual(self.provider.calls, [])

    def test_focus_switching_and_missing_capabilities_degrade_safely(self):
        page1 = self._page(
            "page-1",
            params={
                "demo_time": AxisInterval(0.0, 30.0, low=5.0, up=20.0, locked=False, axis_key="delay").as_dict(),
                "demo_axis": AxisInterval(-1.0, 1.0, low=-0.5, up=0.5, locked=False, axis_key="X").as_dict(),
            },
        )
        page2 = self._page(
            "page-2",
            params={
                "demo_time": AxisInterval(0.0, 30.0, low=0.0, up=10.0, locked=False, axis_key="delay").as_dict(),
                "demo_axis": AxisInterval(-1.0, 1.0, low=0.0, up=1.0, locked=False, axis_key="X").as_dict(),
            },
        )
        page_none = self._page("page-3", kind="test:none", params={})
        page_missing = self._page("page-4", kind="test:missing", params={})
        page_missing_source = self._page("page-5", source_id=None, params={})
        self.workspace.add_page(page1)
        self.workspace.add_page(page2)
        self.workspace.add_page(page_none)
        self.workspace.add_page(page_missing)
        self.workspace.add_page(page_missing_source)
        self.workspace.focus("page-1", "view-1")

        timeline = self._make_timeline()
        bar = self._make_axis_bar()
        self.assertIsNotNone(timeline.interval)
        self.assertIsNotNone(bar.interval)

        self.workspace.focus("page-2", "view-2")
        self.assertEqual(timeline._page_id, "page-2")
        self.assertAlmostEqual(timeline.interval.low, 0.0)
        self.assertAlmostEqual(timeline.interval.up, 10.0)
        self.assertAlmostEqual(bar.interval.low, 0.0)
        self.assertAlmostEqual(bar.interval.up, 1.0)

        for page_id in ("page-3", "page-4", "page-5"):
            with self.subTest(page_id=page_id):
                self.workspace.focus(page_id, "view-1")
                self.assertIsNone(timeline.interval)
                self.assertFalse(timeline.time_interval_control.isEnabled())
                self.assertTrue(timeline.bar.timeline_group.isHidden())
                self.assertIsNone(bar.interval)
                self.assertFalse(bar.interval_control.isEnabled())

        self.workspace.focus("page-1", "view-1")
        self.assertAlmostEqual(timeline.interval.low, 5.0)
        self.assertAlmostEqual(timeline.interval.up, 20.0)
        self.assertAlmostEqual(bar.interval.low, -0.5)
        self.assertAlmostEqual(bar.interval.up, 0.5)

        self.provider.editable = False
        page_ro = self._page("page-6", params={"demo_time": page1.provenance["params"]["demo_time"]})
        self.workspace.add_page(page_ro)
        self.workspace.focus("page-6", "view-1")
        self.assertIsNone(timeline.interval)
        self.assertFalse(timeline.time_interval_control.isEnabled())
        self.provider.editable = True
        self.workspace.focus("page-1", "view-1")
        self.assertIsNotNone(timeline.interval)

    def test_provider_error_and_axes_failure_degrade_safely(self):
        page = self._page(params={"demo_time": AxisInterval(0.0, 30.0, low=5.0, up=20.0, locked=False, axis_key="delay").as_dict()})
        self.workspace.add_page(page, active=True)
        self.data.axes_map["src-broken"] = RuntimeError("axes failed")
        broken = self._page("page-broken", source_id="src-broken", params={})
        self.workspace.add_page(broken)
        timeline = self._make_timeline()
        self.assertIsNotNone(timeline.interval)

        self.provider.error = True
        self.workspace.focus("page-1", "view-1")
        self.assertIsNone(timeline.interval)
        self.provider.error = False
        self.workspace.focus("page-1", "view-1")
        self.assertIsNotNone(timeline.interval)

        self.workspace.focus("page-broken", "view-1")
        self.assertIsNone(timeline.interval)
        self.assertFalse(timeline.time_interval_control.isEnabled())

    def test_real_home_provider_time_binding_and_writeback(self):
        page = self._page(
            "home-1",
            kind="builtin:home",
            source_id="src-home",
            params={"time_range": [1, 3]},
        )
        self.workspace.add_page(page, active=True)
        timeline = self._make_timeline()
        self.assertEqual(timeline._page_id, "home-1")
        self.assertIsNotNone(timeline.interval)
        self.assertAlmostEqual(timeline.interval.low, 20.0)
        self.assertAlmostEqual(timeline.interval.up, 60.0)

        self.workspace.calls.clear()
        self.canvas.refreshed.clear()
        timeline.slider_time.setValue(2)
        # G3-021：只保留 IntervalBinder 一条写回通路（此前 state.remember_interval 会再写一次）。
        self.assertEqual(len(self.workspace.calls), 1)
        call = self.workspace.calls[-1]
        self.assertFalse(call["recompute"])
        self.assertEqual(call["params"]["frame_index"], 2)
        self.assertIsNone(call["params"]["time_range"])
        self.assertIsInstance(call["params"]["time_interval"], dict)
        self.assertIn("view-1", self.canvas.refreshed)
        stored = self.workspace.get_page("home-1").provenance["params"]
        self.assertEqual(stored["frame_index"], 2)
        self.assertIsNone(stored["time_range"])

        self.workspace.calls.clear()
        timeline.interval_committed.emit()
        self.assertEqual(len(self.workspace.calls), 1)
        self.assertTrue(self.workspace.calls[-1]["recompute"])
        self.assertEqual(self.workspace.calls[-1]["params"]["frame_index"], 2)
        self.assertIsNone(self.workspace.calls[-1]["params"]["time_range"])

        space = timeline.space
        timeline._interval = AxisInterval(
            space.minimum, space.maximum, low=20.0, up=60.0, locked=False, axis_key="delay"
        )
        timeline.interval_changed.emit()
        self.assertIsNone(self.workspace.calls[-1]["params"]["frame_index"])
        self.assertEqual(self.workspace.calls[-1]["params"]["time_range"], [1, 3])

    def test_real_home_provider_slice_axis_binding_and_writeback(self):
        page = self._page(
            "home-slice",
            kind="builtin:home",
            source_id="src-home",
            params={
                "slice_info": {"axis": 2, "index": 1},
                "crop_bounds": [0, 4, 0, 2, 1, 1],
            },
        )
        self.workspace.add_page(page, active=True)
        bar = self._make_axis_bar()
        self.assertEqual(bar._page_id, "home-slice")
        self.assertEqual(bar.space.key, "E")
        self.assertIsNotNone(bar.interval)
        self.assertAlmostEqual(bar.interval.low, bar.space.coords[1])
        self.assertAlmostEqual(bar.interval.up, bar.space.coords[1])
        self.assertTrue(bar.interval.locked)

        target = float(bar.space.coords[2])
        bar.interval.set_low(target)
        bar.interval.set_up(target)
        self.workspace.calls.clear()
        bar.interval_changed.emit()
        self.assertEqual(len(self.workspace.calls), 1)
        call = self.workspace.calls[-1]
        self.assertFalse(call["recompute"])
        self.assertEqual(call["params"]["slice_info"]["axis"], 2)
        self.assertEqual(call["params"]["slice_info"]["index"], 2)
        self.assertEqual(call["params"]["crop_bounds"], [0, 4, 0, 2, 2, 2])
        self.assertEqual(call["params"]["axis_interval"]["axis_key"], "E")
        self.assertEqual(call["params"]["mid"], 2)

        self.workspace.calls.clear()
        bar.interval_committed.emit()
        self.assertTrue(self.workspace.calls[-1]["recompute"])

        plain = self._page(
            "home-plain",
            kind="builtin:home",
            source_id="src-home",
            params={"frame_index": 0},
        )
        self.workspace.add_page(plain)
        self.workspace.focus("home-plain", "view-1")
        self.assertIsNone(bar.interval)
        self.assertFalse(bar.interval_control.isEnabled())

    def test_plugin_page_type_opt_in_gets_timeline_and_plain_provider_stays_hidden(self):
        plugin_page = self._page(
            "page-plugin",
            kind="test:demo",
            params={
                "demo_time": AxisInterval(
                    0.0, 30.0, low=5.0, up=20.0, locked=False, axis_key="delay"
                ).as_dict(),
            },
        )
        plain_page = self._page("page-plain", kind="test:plain", params={})
        self.workspace.add_page(plugin_page)
        self.workspace.add_page(plain_page)
        self.workspace.focus("page-plugin", "view-1")

        timeline = self._make_timeline()
        self.assertEqual(timeline._page_id, "page-plugin")
        self.assertIsNotNone(timeline.interval)
        self.assertFalse(timeline.bar.timeline_group.isHidden())
        self.assertTrue(timeline.slider_time.isEnabled())

        self.workspace.calls.clear()
        self.canvas.refreshed.clear()
        timeline.slider_time.setValue(1)
        preview_calls = [call for call in self.workspace.calls if "demo_time" in call["params"]]
        self.assertEqual(len(preview_calls), 1)
        self.assertFalse(preview_calls[-1]["recompute"])
        self.assertIn("view-1", self.canvas.refreshed)

        self.workspace.calls.clear()
        timeline.interval_committed.emit()
        commit_calls = [call for call in self.workspace.calls if "demo_time" in call["params"]]
        self.assertEqual(len(commit_calls), 1)
        self.assertTrue(commit_calls[-1]["recompute"])

        # 未实现可选协议的插件页型：底栏整条隐藏，不留假控件。
        self.workspace.focus("page-plain", "view-2")
        self.assertIsNone(timeline.interval)
        self.assertFalse(timeline.time_interval_control.isEnabled())
        self.assertTrue(timeline.bar.timeline_group.isHidden())
        self.assertFalse(timeline.slider_time.isEnabled())


if __name__ == "__main__":
    unittest.main()
