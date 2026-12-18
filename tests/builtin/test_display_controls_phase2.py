# -*- coding: utf-8 -*-
"""阶段 2 显示控件回归：直方图签名缓存/后台计算、单一区间写回、旋转守卫与预览合并。"""
from __future__ import annotations

import copy
import os
import threading
import time
import unittest
from dataclasses import replace
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("MPLBACKEND", "Agg")

import numpy as np
from PyQt5.QtWidgets import QWidget

from bandscope.builtin.display_controls import entry as display_entry
from bandscope.builtin.display_controls.entry import STATE_SERVICE_ID, DisplayControlsPlugin
from bandscope.builtin.display_controls.widgets import LevelsCard, RotationToolWidget
from bandscope.contracts.data import AxisSpec
from bandscope.contracts.services import (
    CORE_CANVAS,
    CORE_DATA,
    CORE_WORKSPACE,
    EVENT_WORKSPACE_FOCUS_CHANGED,
    EVENT_WORKSPACE_PAGE_UPDATED,
    PageRecord,
    WorkspaceReceipt,
)
from bandscope.core.axis_interval import AxisInterval, AxisSpace
from bandscope.core.drawing_ratio import DrawingRatio
from bandscope.processing.local_enhancement import cumulative_histogram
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


def _axes(time_values=None, *, x_unit="Å⁻¹", y_unit="Å⁻¹"):
    values = np.linspace(0.0, 30.0, 4) if time_values is None else np.asarray(time_values, dtype=np.float64)
    return (
        _axis("X", np.linspace(-1.0, 1.0, 5), label="kx", unit=x_unit),
        _axis("Y", np.linspace(-2.0, 2.0, 3), label="ky", unit=y_unit),
        _axis("E", np.linspace(1.5, -1.5, 4), label="E", unit="eV"),
        _axis("T", values, label="Delay", unit="fs"),
    )


def _snapshot(
    array,
    *,
    metadata=None,
    source_id="s",
    kind="3d",
    scope="displayed_current",
    data_generation=1,
    frame_index=None,
    time_interval=None,
    rotation_deg=0.0,
):
    return SimpleNamespace(
        array=np.asarray(array, dtype=np.float32),
        metadata=dict(metadata or {}),
        source_id=source_id,
        kind=kind,
        scope=scope,
        data_generation=int(data_generation),
        frame_index=frame_index,
        time_interval=time_interval,
        rotation_deg=float(rotation_deg),
        e_flipped=False,
        z_rotated=False,
    )


def _pump_until(app, predicate, *, timeout=5.0, interval=0.01):
    deadline = time.monotonic() + float(timeout)
    while time.monotonic() < deadline:
        app.processEvents()
        if predicate():
            return True
        time.sleep(interval)
    app.processEvents()
    return bool(predicate())


class _FakeWorkspace:
    def __init__(self):
        self.emit = None
        self.pages = {}
        self.views = []
        self.active_page_id = None
        self.active_view_record = None
        self.calls = []

    def add_page(self, page, *, active=False, view_id="view-1"):
        self.pages[str(page.page_id)] = page
        view = SimpleNamespace(
            view_id=str(view_id),
            page_id=str(page.page_id),
            source_id=getattr(page, "source_id", None),
        )
        self.views = [item for item in self.views if item.view_id != str(view_id)]
        self.views.append(view)
        if active:
            self.active_page_id = str(page.page_id)
            self.active_view_record = view
        return page

    def active_page(self):
        return self.pages.get(self.active_page_id)

    def get_page(self, page_id):
        return self.pages.get(str(page_id))

    def active_view(self):
        return self.active_view_record

    def list_views(self):
        return tuple(self.views)

    def _store(self, page_id, params):
        page = self.pages.get(str(page_id))
        if page is None:
            return None
        provenance = copy.deepcopy(dict(page.provenance or {}))
        existing = dict(provenance.get("params") or {})
        existing.update(copy.deepcopy(dict(params)))
        provenance["params"] = existing
        updated = replace(page, provenance=provenance)
        self.pages[str(page_id)] = updated
        return updated

    def update_page_params(self, page_id, params, *, recompute=True):
        self.calls.append(
            {
                "page_id": str(page_id),
                "params": copy.deepcopy(dict(params)),
                "recompute": bool(recompute),
            }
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

    def focus(self, page_id, view_id="view-1"):
        page = self.pages.get(str(page_id))
        self.active_page_id = str(page_id) if page is not None else None
        if page is not None:
            view = SimpleNamespace(
                view_id=str(view_id),
                page_id=str(page.page_id),
                source_id=getattr(page, "source_id", None),
            )
            self.views = [item for item in self.views if item.view_id != str(view_id)]
            self.views.append(view)
            self.active_view_record = view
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
    def __init__(self):
        self.axes_map = {}
        self.ratios = {}
        self.calls = []

    def list_axes(self, source_id=None):
        self.calls.append(("axes", str(source_id)))
        value = self.axes_map.get(str(source_id))
        if isinstance(value, Exception):
            raise value
        if value is None:
            raise KeyError(str(source_id))
        return value

    def drawing_ratio(self, source_id=None):
        self.calls.append(("ratio", str(source_id)))
        return self.ratios.get(str(source_id), DrawingRatio())


class _FakeCanvas:
    def __init__(self):
        self.refreshed = []
        self.snapshots = {}
        self.request_refresh_calls = []
        self.use_request_refresh = False

    def refresh_view(self, view_id):
        self.refreshed.append(str(view_id))

    def request_refresh(
        self,
        view_id,
        *,
        cause,
        quality="exact",
        page_id=None,
        source_id=None,
        display_only=False,
    ):
        if not self.use_request_refresh:
            return {"ok": False, "code": "not_authorized", "message": "denied"}
        self.request_refresh_calls.append(
            {
                "view_id": str(view_id),
                "cause": str(cause),
                "quality": str(quality),
                "page_id": None if page_id is None else str(page_id),
                "source_id": source_id,
                "display_only": bool(display_only),
            }
        )
        return None

    def capture_view_snapshot(self, view_id):
        return self.snapshots.get(str(view_id))


class _BackendPlugin:
    def __init__(self, workspace, data, canvas):
        self.workspace = workspace
        self.data = data
        self.canvas = canvas

    def activate(self, ctx):
        self.workspace.emit = ctx.publish
        ctx.register_service(CORE_WORKSPACE, self.workspace, version="2.0")
        ctx.register_service(CORE_DATA, self.data, version="2.0")
        ctx.register_service(CORE_CANVAS, self.canvas, version="2.0")

    def deactivate(self):
        return None


class _Phase2Case(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def setUp(self):
        self.kernel = make_harness_kernel()
        self.workspace = _FakeWorkspace()
        self.data = _FakeData()
        self.canvas = _FakeCanvas()
        self.backend = _BackendPlugin(self.workspace, self.data, self.canvas)
        self.kernel.activate(self.backend, plugin_id="test.backend", version="2.0.0")
        self.plugin = DisplayControlsPlugin()
        self.controls_instance = self.kernel.activate(
            self.plugin, plugin_id="builtin.display_controls", version="2.0.0"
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

    def _page(self, page_id, *, kind="builtin:home", source_id="s", params=None):
        return PageRecord(
            page_id=str(page_id),
            source_id=str(source_id),
            parent_page_id=None,
            page_kind=str(kind),
            owner_plugin_id="builtin.display_controls",
            title=str(page_id),
            provenance={"params": dict(params or {})},
        )

    def _add_page(self, page_id, *, kind="builtin:home", source_id="s", params=None, view_id="view-1", active=True):
        page = self._page(page_id, kind=kind, source_id=source_id, params=params)
        self.workspace.add_page(page, active=active, view_id=view_id)
        return page

    def _configure_rotation_sources(self):
        self.data.axes_map["s-ratio"] = _axes()
        self.data.ratios["s-ratio"] = DrawingRatio(x=2.0, y=1.0, e=1.0)
        self.data.axes_map["s-units"] = _axes(x_unit="Å⁻¹", y_unit="eV")
        self.data.ratios["s-units"] = DrawingRatio()
        self.data.axes_map["s-ok"] = _axes()
        self.data.ratios["s-ok"] = DrawingRatio()
        self._add_page("p-ratio", source_id="s-ratio", params={"frame_index": 0}, view_id="v-ratio")
        self._add_page("p-units", source_id="s-units", params={"frame_index": 0}, view_id="v-units")
        self._add_page("p-ok", source_id="s-ok", params={"frame_index": 0}, view_id="v-ok")
        self._add_page("p-zero", source_id="s-ok", params={"frame_index": 0}, view_id="v-zero")


class HistogramCacheTests(_Phase2Case):
    def test_signature_ignores_display_mapping_and_tracks_frozen_range(self):
        page = self._page("p-sig", source_id="src", params={"frame_index": 0, "display_style": {"levels": (0, 50, 100)}, "colormap": "magma"})
        self.workspace.add_page(page)
        base = _snapshot(
            [1.0, 2.0, 2.0, 5.0],
            source_id="src",
            frame_index=0,
            metadata={"aggregation": "single_frame", "frame_index": 0, "display_style": {"levels": (0, 50, 100)}, "colormap": "magma"},
        )
        first = self.state.histogram_signature("p-sig", base)
        styled = _snapshot(
            [1.0, 2.0, 2.0, 5.0],
            source_id="src",
            frame_index=0,
            metadata={"aggregation": "single_frame", "frame_index": 0, "display_style": {"levels": (10, 60, 90)}, "colormap": "viridis"},
        )
        self.assertEqual(first, self.state.histogram_signature("p-sig", styled))  # 仅改颜色/色带
        # 页面参数中的 display_style/colormap 变化同样不改变签名。
        self.workspace.update_page_params(
            "p-sig",
            {"display_style": {"levels": (20, 70, 95)}, "colormap": "plasma"},
            recompute=False,
        )
        self.assertEqual(first, self.state.histogram_signature("p-sig", styled))

        ranged_page = self._page("p-range", source_id="src", params={"time_range": None})
        self.workspace.add_page(ranged_page)
        ranged = _snapshot(
            [1.0, 2.0, 2.0, 5.0],
            source_id="src",
            metadata={"aggregation": "time_interval_sum", "time_range": [0, 1], "time_interval": {"low": 0.0, "up": 30.0}},
        )
        before_range = self.state.histogram_signature("p-range", ranged)
        self.workspace.update_page_params("p-range", {"time_range": [0, 2]}, recompute=False)
        after_range = _snapshot(
            [1.0, 2.0, 2.0, 5.0],
            source_id="src",
            metadata={"aggregation": "time_interval_sum", "time_range": [0, 2], "time_interval": {"low": 0.0, "up": 60.0}},
        )
        self.assertNotEqual(before_range, self.state.histogram_signature("p-range", after_range))

    def test_plan_apply_cache_hit_and_stale_discard(self):
        page = self._page("p-h", source_id="src", params={"frame_index": 0})
        self.workspace.add_page(page)
        snap = _snapshot([1.0, 2.0, 2.0, 5.0], source_id="src", frame_index=0)
        job = self.state.plan_histogram_update("p-h", snap)
        self.assertIsNotNone(job)
        hist = self.state.compute_histogram_array(snap.array)
        self.assertTrue(self.state.apply_histogram_result(job["page_id"], job["token"], job["signature"], hist))
        self.assertEqual(self.state.histogram_stats()["computes"], 1)
        # 同一数据/范围再次请求：缓存命中，不发起新任务。
        self.assertIsNone(self.state.plan_histogram_update("p-h", snap))
        self.assertEqual(self.state.histogram_stats()["cache_hits"], 1)
        # 新数据到来时旧任务结果过期丢弃。
        snap2 = _snapshot([1.0, 9.0, 9.0, 9.0], source_id="src", frame_index=1)
        job_old = self.state.plan_histogram_update("p-h", snap2)
        snap3 = _snapshot([0.5, 0.5, 0.5, 0.5], source_id="src", frame_index=2)
        job_new = self.state.plan_histogram_update("p-h", snap3)
        self.assertGreater(job_new["token"], job_old["token"])
        old_hist = self.state.compute_histogram_array(snap2.array)
        self.assertFalse(self.state.apply_histogram_result(job_old["page_id"], job_old["token"], job_old["signature"], old_hist))
        self.assertEqual(self.state.histogram_stats()["stale_discarded"], 1)
        new_hist = self.state.compute_histogram_array(snap3.array)
        self.assertTrue(self.state.apply_histogram_result(job_new["page_id"], job_new["token"], job_new["signature"], new_hist))
        expected = cumulative_histogram(snap3.array)
        np.testing.assert_array_equal(self.state.histogram("p-h")["counts"], expected["counts"])
        # 页面删除后缓存清空，迟到结果不再落地。
        self.state.forget_page("p-h")
        self.assertIsNone(self.state.histogram("p-h"))
        self.assertFalse(self.state.apply_histogram_result(job_new["page_id"], job_new["token"], job_new["signature"], new_hist))

    def test_entry_runs_histogram_off_ui_thread_once_per_signature(self):
        page = self._add_page("hist-1", source_id="src-h", params={"frame_index": 0}, view_id="v-h")
        self.workspace.focus("hist-1", "v-h")
        array = np.array([1.0, 2.0, 2.0, 5.0], dtype=np.float32)
        style_meta = {"levels": (0, 50, 100)}
        self.canvas.snapshots["v-h"] = _snapshot(
            array,
            source_id="src-h",
            frame_index=0,
            metadata={"aggregation": "single_frame", "frame_index": 0, "display_style": style_meta, "colormap": "magma"},
        )
        events = []
        self.state.add_listener(lambda name, payload: events.append((name, payload)))
        idents = []
        original = self.state.compute_histogram_array

        def counted(values):
            idents.append(threading.get_ident())
            return original(values)

        self.state.compute_histogram_array = counted
        payload = {"view_id": "v-h", "page_id": "hist-1", "view_kind": "3d"}
        self.plugin._on_canvas_view_rendered(payload)
        # 渲染尚未结束时再次触发（或聚焦触发）：同签名只算一次。
        self.plugin._on_canvas_view_rendered(payload)
        self.assertTrue(_pump_until(self.app, lambda: self.state.histogram("hist-1") is not None))
        self.assertEqual(len(idents), 1)
        self.assertNotEqual(idents[0], threading.get_ident())
        expected = cumulative_histogram(array)
        np.testing.assert_array_equal(self.state.histogram("hist-1")["counts"], expected["counts"])
        self.assertTrue(any(name == "histogram_changed" for name, _ in events))
        self.assertEqual(self.state.histogram_stats()["computes"], 1)
        hits_before = self.state.histogram_stats()["cache_hits"]
        self.assertGreaterEqual(hits_before, 1)

        # 只改颜色/色带/色阶：签名不变，不重算。
        self.workspace.update_page_params(
            "hist-1",
            {"display_style": {"levels": (10, 60, 90)}, "colormap": "viridis"},
            recompute=False,
        )
        self.canvas.snapshots["v-h"] = _snapshot(
            array,
            source_id="src-h",
            frame_index=0,
            metadata={"aggregation": "single_frame", "frame_index": 0, "display_style": {"levels": (10, 60, 90)}, "colormap": "viridis"},
        )
        self.plugin._on_canvas_view_rendered(payload)
        process_events(self.app)
        self.assertEqual(len(idents), 1)
        self.assertGreater(self.state.histogram_stats()["cache_hits"], hits_before)

        # 帧变化：数据变化 → 重算一次并更新直方图。
        frame_array = np.array([2.0, 4.0, 8.0], dtype=np.float32)
        self.workspace.update_page_params("hist-1", {"frame_index": 1}, recompute=False)
        self.canvas.snapshots["v-h"] = _snapshot(
            frame_array,
            source_id="src-h",
            frame_index=1,
            metadata={"aggregation": "single_frame", "frame_index": 1, "display_style": {"levels": (10, 60, 90)}, "colormap": "viridis"},
        )
        self.plugin._on_canvas_view_rendered(payload)
        new_expected = cumulative_histogram(frame_array)
        self.assertTrue(
            _pump_until(
                self.app,
                lambda: self.state.histogram("hist-1") is not None
                and np.array_equal(self.state.histogram("hist-1")["counts"], new_expected["counts"]),
            )
        )
        self.assertEqual(len(idents), 2)
        self.assertEqual(self.state.histogram_stats()["computes"], 2)

        # 已有直方图时聚焦事件不重复捕获/计算。
        self.plugin._on_focus_changed({"view_id": "v-h", "page_id": "hist-1"})
        process_events(self.app)
        self.assertEqual(len(idents), 2)

    def test_levels_card_keeps_per_page_histogram_when_switching_pages(self):
        self._add_page("p-one", source_id="s", params={"frame_index": 0}, view_id="v1")
        self._add_page("p-two", source_id="s", params={"frame_index": 1}, view_id="v2")
        snap_one = _snapshot([1.0, 2.0, 2.0, 5.0], source_id="s", frame_index=0)
        snap_two = _snapshot([10.0, 20.0], source_id="s", frame_index=1)
        for page_id, snap in (("p-one", snap_one), ("p-two", snap_two)):
            job = self.state.plan_histogram_update(page_id, snap)
            hist = self.state.compute_histogram_array(snap.array)
            self.assertTrue(self.state.apply_histogram_result(job["page_id"], job["token"], job["signature"], hist))
        card = LevelsCard(None, service=self.state)
        self.addCleanup(card.deleteLater)
        card.bind_page("p-one")
        self.assertEqual(card.levels_editor._histogram["total"], 4)
        card.bind_page("p-two")
        self.assertEqual(card.levels_editor._histogram["total"], 2)
        card.bind_page("p-one")
        self.assertEqual(card.levels_editor._histogram["total"], 4)
        np.testing.assert_array_equal(
            card.levels_editor._histogram["counts"], cumulative_histogram(snap_one.array)["counts"]
        )


class IntervalSingleWriteBackTests(_Phase2Case):
    def _home_axes(self):
        return _axes(np.linspace(0.0, 60.0, 4))

    def test_timeline_preview_and_commit_write_once_with_mapping_time_interval(self):
        self.data.axes_map["src-home"] = self._home_axes()
        self._add_page("home-time", source_id="src-home", params={"frame_index": 0}, view_id="view-1")
        self.workspace.focus("home-time", "view-1")
        timeline = display_entry.create_timeline_bar(self.parent, self.ctx)
        self.assertEqual(timeline._page_id, "home-time")
        self.assertIsNotNone(timeline.interval)
        self.workspace.calls.clear()
        self.canvas.refreshed.clear()

        timeline.slider_time.setValue(2)
        self.assertEqual(len(self.workspace.calls), 1)
        call = self.workspace.calls[-1]
        self.assertEqual(call["page_id"], "home-time")
        self.assertFalse(call["recompute"])
        self.assertEqual(call["params"]["frame_index"], 2)
        self.assertIsNone(call["params"]["time_range"])
        interval_param = call["params"]["time_interval"]
        self.assertIsInstance(interval_param, dict)
        self.assertIn("low", interval_param)
        self.assertIn("up", interval_param)
        self.assertIn("view-1", self.canvas.refreshed)

        # 区间拖动预览：控件 _remember 只更新内存缓存，写回只发生一次。
        space = timeline.space
        timeline._interval = AxisInterval(
            space.minimum, space.maximum, low=20.0, up=40.0, locked=False, axis_key="delay"
        )
        self.workspace.calls.clear()
        self.canvas.refreshed.clear()
        timeline._on_time_preview()
        self.assertEqual(len(self.workspace.calls), 1)
        preview_call = self.workspace.calls[-1]
        self.assertFalse(preview_call["recompute"])
        self.assertIsNone(preview_call["params"]["frame_index"])
        self.assertEqual(preview_call["params"]["time_range"], [1, 2])
        self.assertIsInstance(preview_call["params"]["time_interval"], dict)
        self.assertIn("view-1", self.canvas.refreshed)

        self.workspace.calls.clear()
        timeline._on_time_commit()
        self.assertEqual(len(self.workspace.calls), 1)
        commit_call = self.workspace.calls[-1]
        self.assertTrue(commit_call["recompute"])
        self.assertEqual(commit_call["params"]["time_range"], [1, 2])
        self.assertIsInstance(commit_call["params"]["time_interval"], dict)

    def test_axis_interval_bar_single_write_back(self):
        self.data.axes_map["src-home"] = self._home_axes()
        self._add_page(
            "home-slice",
            source_id="src-home",
            params={"slice_info": {"axis": 2, "index": 1}, "crop_bounds": [0, 4, 0, 2, 1, 1]},
            view_id="view-2",
        )
        self.workspace.focus("home-slice", "view-2")
        bar = display_entry.create_axis_interval_bar(self.parent, self.ctx)
        self.assertEqual(bar._page_id, "home-slice")
        self.assertIsNotNone(bar.interval)
        self.assertEqual(bar.space.key, "E")
        target = float(bar.space.coords[2])
        bar.interval.set_low(target)
        bar.interval.set_up(target)
        self.workspace.calls.clear()
        self.canvas.refreshed.clear()
        bar._on_controller_preview()
        self.assertEqual(len(self.workspace.calls), 1)
        call = self.workspace.calls[-1]
        self.assertFalse(call["recompute"])
        self.assertEqual(call["params"]["slice_info"]["axis"], 2)
        self.assertEqual(call["params"]["slice_info"]["index"], 2)
        self.assertEqual(call["params"]["crop_bounds"], [0, 4, 0, 2, 2, 2])
        self.assertIsInstance(call["params"]["axis_interval"], dict)
        self.assertIn("view-2", self.canvas.refreshed)

        self.workspace.calls.clear()
        bar._on_controller_commit()
        self.assertEqual(len(self.workspace.calls), 1)
        self.assertTrue(self.workspace.calls[-1]["recompute"])
        self.assertEqual(self.workspace.calls[-1]["params"]["slice_info"]["index"], 2)

    def test_cache_interval_is_memory_only_and_remember_interval_uses_mapping_schema(self):
        self._add_page("p-cache", source_id="src-home", params={"frame_index": 0}, view_id="view-c")
        space = AxisSpace("delay", np.array([0.0, 10.0, 20.0, 30.0]), label="Delay", unit="fs", source="file")
        interval = space.as_interval(low=5.0, up=25.0, locked=False)
        self.workspace.calls.clear()
        self.state.cache_interval("p-cache", "time", space, interval)
        self.assertEqual(self.workspace.calls, [])
        restored = self.state.restore_interval("p-cache", "time", space)
        self.assertIsNotNone(restored)
        self.assertAlmostEqual(restored.low, 5.0)
        self.assertAlmostEqual(restored.up, 25.0)

        self.state.remember_interval("p-cache", "time", space, interval)
        self.assertEqual(len(self.workspace.calls), 1)
        params = self.workspace.calls[-1]["params"]
        self.assertIsInstance(params["time_interval"], dict)
        self.assertEqual(params["time_interval"]["low"], 5.0)
        self.assertEqual(params["time_interval"]["up"], 25.0)
        self.assertNotIsInstance(params["time_interval"], list)

        # 页面参数中的 time_interval 映射可在切页后回读恢复。
        self.state.forget_page("p-cache")
        self.assertIsNone(self.state.restore_interval("p-cache", "time", space))
        self.state.load_page_state("p-cache", {"time_interval": params["time_interval"]}, view_id="view-c")
        restored_again = self.state.restore_interval("p-cache", "time", space)
        self.assertIsNotNone(restored_again)
        self.assertAlmostEqual(restored_again.low, 5.0)
        self.assertAlmostEqual(restored_again.up, 25.0)


class RotationGuardAndPreviewTests(_Phase2Case):
    def _configure_rotation_sources(self):
        self.data.axes_map["s-ratio"] = _axes()
        self.data.ratios["s-ratio"] = DrawingRatio(x=2.0, y=1.0, e=1.0)
        self.data.axes_map["s-units"] = _axes(x_unit="Å⁻¹", y_unit="eV")
        self.data.ratios["s-units"] = DrawingRatio()
        self.data.axes_map["s-ok"] = _axes()
        self.data.ratios["s-ok"] = DrawingRatio()
        self._add_page("p-ratio", source_id="s-ratio", params={"frame_index": 0}, view_id="v-ratio")
        self._add_page("p-units", source_id="s-units", params={"frame_index": 0}, view_id="v-units")
        self._add_page("p-ok", source_id="s-ok", params={"frame_index": 0}, view_id="v-ok")
        self._add_page("p-zero", source_id="s-ok", params={"frame_index": 0}, view_id="v-zero")

    def test_guard_rejects_unequal_ratio_or_units_and_resets_to_zero(self):
        self._configure_rotation_sources()
        self.assertFalse(self.state.rotation_allowed("v-ratio"))
        self.assertFalse(self.state.rotation_allowed("v-units"))
        self.assertTrue(self.state.rotation_allowed("v-ok"))
        self.workspace.calls.clear()
        self.canvas.refreshed.clear()
        events = []
        self.state.add_listener(lambda name, payload: events.append((name, payload)))

        self.assertEqual(self.state.preview_rotation("v-ratio", 30.0), 0.0)
        controller = self.state.rotation("v-ratio")
        self.assertAlmostEqual(controller.angle, 0.0)
        self.assertFalse(controller.previewing)
        self.assertEqual(self.workspace.calls, [])
        self.assertEqual(self.canvas.refreshed, [])
        self.assertEqual(self.state.rotation_preview_stats()["rejected"], 1)
        rejected = [payload for name, payload in events if name == "rotation_rejected"]
        self.assertEqual(len(rejected), 1)
        reset = [payload for name, payload in events if name == "rotation_changed"]
        self.assertTrue(reset and reset[-1].get("rejected") is True and reset[-1]["angle"] == 0.0)

        self.assertIsNone(self.state.commit_rotation("v-ratio", 45.0))
        self.assertAlmostEqual(controller.angle, 0.0)
        self.assertEqual(self.workspace.calls, [])
        self.assertEqual(self.canvas.refreshed, [])
        self.assertEqual(self.state.rotation_preview_stats()["rejected"], 2)
        self.assertIsNone(self.state.commit_rotation("v-units", 15.0))
        self.assertAlmostEqual(self.state.rotation("v-units").angle, 0.0)
        self.assertEqual(self.workspace.calls, [])

        # 控件收到拒绝事件后同步归零（即便正在编辑数字框）。
        widget = RotationToolWidget(None, service=self.state, view_id="v-ratio")
        self.addCleanup(widget.dispose)
        self.addCleanup(widget.deleteLater)
        widget.dial.angle_changed.emit(30.0)
        self.assertAlmostEqual(widget.current_angle(), 0.0)
        self.assertAlmostEqual(widget.dial.angle(), 0.0)
        self.assertEqual(self.workspace.calls, [])

    def test_previews_coalesce_and_commit_flushes_single_write(self):
        self._configure_rotation_sources()
        scheduled = []
        self.state.set_preview_scheduler(lambda delay, callback: scheduled.append((delay, callback)))
        widget = RotationToolWidget(None, service=self.state, view_id="v-ok")
        self.addCleanup(widget.dispose)
        self.addCleanup(widget.deleteLater)
        self.workspace.calls.clear()
        self.canvas.refreshed.clear()

        for step in range(1, 51):
            widget.dial.angle_changed.emit(float(step))
            if step == 25:
                self.assertAlmostEqual(widget.current_angle(), 25.0)
        controller = self.state.rotation("v-ok")
        self.assertAlmostEqual(controller.angle, 50.0)
        # 控件立即跟随输入，但拖动期间不写参数、不刷新、只安排一次合并预览。
        self.assertAlmostEqual(widget.current_angle(), 50.0)
        self.assertAlmostEqual(widget.dial.angle(), 50.0)
        self.assertEqual(len(scheduled), 1)
        self.assertEqual(scheduled[0][0], 16)
        self.assertEqual(self.workspace.calls, [])
        self.assertEqual(self.canvas.refreshed, [])
        stats = self.state.rotation_preview_stats()
        self.assertEqual(stats["dispatched"], 0)
        self.assertEqual(stats["coalesced"], 49)

        scheduled[0][1]()
        self.assertEqual(len(self.workspace.calls), 1)
        preview_call = self.workspace.calls[-1]
        self.assertFalse(preview_call["recompute"])
        self.assertEqual(preview_call["params"]["rotation_deg"], 50.0)
        self.assertEqual(self.canvas.refreshed, ["v-ok"])
        self.assertEqual(self.state.rotation_preview_stats()["dispatched"], 1)

        # 松手精确提交一次。
        self.workspace.calls.clear()
        self.canvas.refreshed.clear()
        widget.dial.drag_finished.emit(50.0)
        self.assertEqual(len(self.workspace.calls), 1)
        commit_call = self.workspace.calls[-1]
        self.assertFalse(commit_call["recompute"])
        self.assertEqual(commit_call["params"]["rotation_deg"], 50.0)
        self.assertEqual(self.canvas.refreshed, ["v-ok"])
        self.assertIsNotNone(widget.last_request)
        self.assertAlmostEqual(widget.last_request.angle, 50.0)
        self.assertTrue(self.state.accept_rotation_result("v-ok", widget.last_request, 50.0))
        self.assertEqual(self.state.rotation("v-ok").applied_revision, 1)

        # 程序回填（页面参数回读）不触发新的预览/提交循环。
        calls_after_commit = len(self.workspace.calls)
        scheduled_before = len(scheduled)
        self.state.load_page_state("p-ok", {"rotation_deg": 33.0}, view_id="v-ok")
        self.assertAlmostEqual(widget.current_angle(), 33.0)
        self.assertAlmostEqual(controller.angle, 33.0)
        self.assertEqual(len(self.workspace.calls), calls_after_commit)
        self.assertEqual(len(scheduled), scheduled_before)
        widget.set_angle(12.0)
        self.assertAlmostEqual(widget.current_angle(), 12.0)
        self.assertEqual(len(self.workspace.calls), calls_after_commit)
        self.assertEqual(len(scheduled), scheduled_before)

    def test_commit_cancels_pending_preview(self):
        self._configure_rotation_sources()
        scheduled = []
        self.state.set_preview_scheduler(lambda delay, callback: scheduled.append((delay, callback)))
        self.state.preview_rotation("v-ok", 20.0)
        self.assertEqual(len(scheduled), 1)
        self.workspace.calls.clear()
        request = self.state.commit_rotation("v-ok", 25.0)
        self.assertIsNotNone(request)
        self.assertEqual(len(self.workspace.calls), 1)
        self.assertEqual(self.workspace.calls[-1]["params"]["rotation_deg"], 25.0)
        # 旧预览被取消：触发已排队的回调不会补写 20 度。
        scheduled[0][1]()
        self.assertEqual(len(self.workspace.calls), 1)
        self.assertEqual(self.state.rotation_preview_stats()["cancelled"], 1)
        self.assertEqual(self.state.rotation("v-ok").angle, 25.0)

    def test_rotation_angle_restored_per_page(self):
        self._configure_rotation_sources()
        widget = RotationToolWidget(None, service=self.state, view_id="v-zero")
        self.addCleanup(widget.dispose)
        self.addCleanup(widget.deleteLater)
        self.workspace.calls.clear()
        self.state.load_page_state("p-ok", {"rotation_deg": 30.0}, view_id="v-zero")
        self.assertAlmostEqual(self.state.rotation("v-zero").angle, 30.0)
        self.assertAlmostEqual(widget.current_angle(), 30.0)
        self.state.load_page_state("p-zero", {"frame_index": 0}, view_id="v-zero")
        self.assertAlmostEqual(self.state.rotation("v-zero").angle, 0.0)
        self.assertAlmostEqual(widget.current_angle(), 0.0)
        self.assertEqual(self.workspace.calls, [])


class RefreshContractRoutingTests(_Phase2Case):
    def _home_page(self, page_id="home-time", view_id="view-1"):
        self.data.axes_map["src-home"] = _axes(np.linspace(0.0, 60.0, 4))
        self._add_page(page_id, source_id="src-home", params={"frame_index": 0}, view_id=view_id)
        self.workspace.focus(page_id, view_id)
        self.canvas.use_request_refresh = True
        self.workspace.calls.clear()
        self.canvas.refreshed.clear()
        self.canvas.request_refresh_calls.clear()
        return page_id, view_id

    @staticmethod
    def _calls(canvas, **expected):
        return [
            call
            for call in canvas.request_refresh_calls
            if all(call.get(key) == value for key, value in expected.items())
        ]

    def test_levels_drag_previews_display_only_then_exact_on_release(self):
        page_id, view_id = self._home_page()
        card = display_entry.create_levels_card(self.parent, self.ctx)
        self.assertEqual(card._page_id, page_id)
        self.workspace.calls.clear()
        self.canvas.request_refresh_calls.clear()

        card.levels_editor.black.sliderPressed.emit()
        for value in (11, 12, 13):
            card.levels_editor.black.setValue(value)
        self.assertEqual(len(self.workspace.calls), 3)
        previews = self._calls(
            self.canvas, quality="preview", cause="levels_drag", display_only=True,
            page_id=page_id, source_id="src-home", view_id=view_id,
        )
        self.assertEqual(len(previews), 3)
        self.assertEqual(self._calls(self.canvas, quality="exact"), [])

        self.canvas.request_refresh_calls.clear()
        self.workspace.calls.clear()
        card.levels_editor.black.sliderReleased.emit()
        self.assertEqual(len(self.workspace.calls), 1)
        self.assertFalse(self.workspace.calls[-1]["recompute"])
        exact = self._calls(
            self.canvas, quality="exact", cause="levels_commit", display_only=True,
            page_id=page_id, source_id="src-home", view_id=view_id,
        )
        self.assertEqual(len(exact), 1)
        self.assertEqual(len(self.canvas.request_refresh_calls), 1)
        self.assertEqual(
            self.workspace.get_page(page_id).provenance["params"]["display_style"]["levels"],
            (13.0, 50.0, 100.0),
        )

        # 色带范围拖动同样预览/松手精确。
        self.canvas.request_refresh_calls.clear()
        self.workspace.calls.clear()
        card.colormap_range_editor.cmap_low.sliderPressed.emit()
        card.colormap_range_editor.cmap_low.setValue(150)
        card.colormap_range_editor.cmap_high.setValue(850)
        previews = self._calls(
            self.canvas, quality="preview", cause="colormap_range", display_only=True,
        )
        self.assertEqual(len(previews), 2)
        self.canvas.request_refresh_calls.clear()
        card.colormap_range_editor.cmap_low.sliderReleased.emit()
        exact = self._calls(self.canvas, quality="exact", cause="colormap_range", display_only=True)
        self.assertEqual(len(exact), 1)
        self.assertEqual(self._calls(self.canvas, quality="preview"), [])

        # 色带选择为离散提交：单次精确、display_only。
        self.canvas.request_refresh_calls.clear()
        self.assertTrue(card.colormap_selector.set_colormap("plasma", notify=True))
        self.assertEqual(len(self.canvas.request_refresh_calls), 1)
        call = self.canvas.request_refresh_calls[0]
        self.assertEqual(call["quality"], "exact")
        self.assertEqual(call["cause"], "colormap")
        self.assertTrue(call["display_only"])

        # 程序回填：卡片静默同步，不触发新的刷新请求循环。
        self.canvas.request_refresh_calls.clear()
        self.workspace.calls.clear()
        card.sync_from_state()
        self.assertEqual(self.canvas.request_refresh_calls, [])
        self.assertEqual(self.workspace.calls, [])
        self.assertEqual(card.levels_editor.black.value(), 13)

    def test_opacity_drag_previews_and_release_commits_exact_once(self):
        page_id, view_id = self._home_page()
        card = display_entry.create_opacity_card(self.parent, self.ctx)
        self.assertEqual(card._page_id, page_id)
        editor = card.opacity_editor
        self.workspace.calls.clear()
        self.canvas.request_refresh_calls.clear()

        points = [[0.0, 0.0], [0.25, 0.6], [1.0, 1.0]]
        editor.set_points(points)
        # 控件自身立即跟随输入（不等待画布刷新）。
        self.assertEqual(editor.points(), [[0.0, 0.0], [0.25, 0.6], [1.0, 1.0]])
        editor.valueChanged.emit()
        more = [[0.0, 0.0], [0.25, 0.4], [1.0, 1.0]]
        editor.set_points(more)
        self.assertEqual(editor.points(), [[0.0, 0.0], [0.25, 0.4], [1.0, 1.0]])
        editor.valueChanged.emit()
        self.assertEqual(
            self.state.display_style(page_id)["opacity"]["points"],
            [[0.0, 0.0], [0.25, 0.4], [1.0, 1.0]],
        )
        previews = self._calls(
            self.canvas, quality="preview", cause="opacity_drag", display_only=True,
            page_id=page_id, source_id="src-home", view_id=view_id,
        )
        self.assertEqual(len(previews), 2)
        self.assertEqual(self._calls(self.canvas, quality="exact"), [])

        self.canvas.request_refresh_calls.clear()
        self.workspace.calls.clear()
        editor.valueCommitted.emit()
        self.assertEqual(len(self.workspace.calls), 1)
        self.assertFalse(self.workspace.calls[-1]["recompute"])
        exact = self._calls(
            self.canvas, quality="exact", cause="opacity_commit", display_only=True,
            page_id=page_id, source_id="src-home", view_id=view_id,
        )
        self.assertEqual(len(exact), 1)
        self.assertEqual(len(self.canvas.request_refresh_calls), 1)

        # 再次提交但没有新的拖动预览时，不重复发精确刷新。
        self.canvas.request_refresh_calls.clear()
        editor.valueCommitted.emit()
        self.assertEqual(self.canvas.request_refresh_calls, [])

        # 程序回填不触发预览/提交循环。
        self.canvas.request_refresh_calls.clear()
        card.sync_from_state()
        self.assertEqual(self.canvas.request_refresh_calls, [])

    def test_timeline_and_axis_interval_send_preview_then_exact_requests(self):
        page_id, view_id = self._home_page()
        timeline = display_entry.create_timeline_bar(self.parent, self.ctx)
        self.assertEqual(timeline._page_id, page_id)
        self.workspace.calls.clear()
        self.canvas.request_refresh_calls.clear()

        timeline.slider_time.setValue(2)
        self.assertEqual(len(self.workspace.calls), 1)
        self.assertFalse(self.workspace.calls[-1]["recompute"])
        previews = self._calls(
            self.canvas, quality="preview", cause="timeline_drag", display_only=False,
            page_id=page_id, source_id="src-home", view_id=view_id,
        )
        self.assertEqual(len(previews), 1)

        # 改变为区间后再次预览：控件写回一次、预览请求一次。
        space = timeline.space
        timeline._interval = AxisInterval(
            space.minimum, space.maximum, low=20.0, up=40.0, locked=False, axis_key="delay"
        )
        self.workspace.calls.clear()
        self.canvas.request_refresh_calls.clear()
        timeline._on_time_preview()
        self.assertEqual(len(self.workspace.calls), 1)
        self.assertFalse(self.workspace.calls[-1]["recompute"])
        self.assertEqual(self.workspace.calls[-1]["params"]["time_range"], [1, 2])
        self.assertEqual(
            len(self._calls(self.canvas, quality="preview", cause="timeline_drag")), 1
        )
        self.workspace.calls.clear()
        self.canvas.request_refresh_calls.clear()
        timeline._on_time_commit()
        self.assertEqual(len(self.workspace.calls), 1)
        self.assertTrue(self.workspace.calls[-1]["recompute"])
        exact = self._calls(
            self.canvas, quality="exact", cause="timeline_commit", display_only=False,
            page_id=page_id, source_id="src-home", view_id=view_id,
        )
        self.assertEqual(len(exact), 1)

        # 轴区间条：预览与提交同样走 request_refresh（一次写回、一次请求）。
        axes = _axes(np.linspace(0.0, 60.0, 4))
        self.data.axes_map["src-home"] = axes
        self._add_page(
            "home-slice",
            source_id="src-home",
            params={"slice_info": {"axis": 2, "index": 1}, "crop_bounds": [0, 4, 0, 2, 1, 1]},
            view_id="view-2",
        )
        self.workspace.focus("home-slice", "view-2")
        bar = display_entry.create_axis_interval_bar(self.parent, self.ctx)
        self.assertEqual(bar._page_id, "home-slice")
        target = float(bar.space.coords[2])
        bar.interval.set_low(target)
        bar.interval.set_up(target)
        self.workspace.calls.clear()
        self.canvas.request_refresh_calls.clear()
        bar._on_controller_preview()
        self.assertEqual(len(self.workspace.calls), 1)
        self.assertFalse(self.workspace.calls[-1]["recompute"])
        self.assertEqual(
            len(self._calls(
                self.canvas, quality="preview", cause="axis_interval", display_only=False,
                page_id="home-slice", source_id="src-home", view_id="view-2",
            )),
            1,
        )
        self.workspace.calls.clear()
        self.canvas.request_refresh_calls.clear()
        bar._on_controller_commit()
        self.assertEqual(len(self.workspace.calls), 1)
        self.assertTrue(self.workspace.calls[-1]["recompute"])
        self.assertEqual(
            len(self._calls(
                self.canvas, quality="exact", cause="axis_interval", display_only=False,
                page_id="home-slice", source_id="src-home", view_id="view-2",
            )),
            1,
        )

    def test_rotation_flush_and_commit_use_preview_and_exact_requests(self):
        self._configure_rotation_sources()
        self.canvas.use_request_refresh = True
        scheduled = []
        self.state.set_preview_scheduler(lambda delay, callback: scheduled.append((delay, callback)))
        self.workspace.calls.clear()
        self.canvas.request_refresh_calls.clear()
        for step in range(1, 6):
            self.state.preview_rotation("v-ok", float(step))
        self.assertEqual(len(scheduled), 1)
        self.assertEqual(self.workspace.calls, [])
        self.assertEqual(self.canvas.request_refresh_calls, [])
        scheduled[0][1]()
        self.assertEqual(len(self.workspace.calls), 1)
        self.assertFalse(self.workspace.calls[-1]["recompute"])
        self.assertEqual(
            len(self._calls(
                self.canvas, quality="preview", cause="rotation_drag", display_only=False,
                page_id="p-ok", source_id="s-ok", view_id="v-ok",
            )),
            1,
        )
        self.canvas.request_refresh_calls.clear()
        self.workspace.calls.clear()
        request = self.state.commit_rotation("v-ok", 30.0)
        self.assertIsNotNone(request)
        self.assertEqual(len(self.workspace.calls), 1)
        exact = self._calls(
            self.canvas, quality="exact", cause="rotation_commit", display_only=False,
            page_id="p-ok", source_id="s-ok", view_id="v-ok",
        )
        self.assertEqual(len(exact), 1)

    def test_denied_request_refresh_falls_back_to_legacy_refresh_view(self):
        page_id, view_id = self._home_page()
        self.canvas.use_request_refresh = False  # 服务代理拒绝（未列入 ICanvasService 契约）
        self.state.set_levels(page_id, 10.0, 40.0, 90.0)
        self.assertEqual(len(self.workspace.calls), 1)
        self.assertEqual(self.canvas.refreshed, [view_id])
        self.assertEqual(self.canvas.request_refresh_calls, [])


if __name__ == "__main__":
    unittest.main()