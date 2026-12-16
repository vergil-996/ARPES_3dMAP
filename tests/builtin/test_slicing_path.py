# -*- coding: utf-8 -*-
"""builtin.slicing 路径切片、选点工具、底条与旋转共存的 2.0 架构覆盖。"""
from __future__ import annotations

import io
import json
import math
import os
import sys
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("MPLBACKEND", "Agg")

import numpy as np

from PyQt5.QtCore import QCoreApplication, QEvent
from PyQt5.QtWidgets import QApplication

from bandscope.contracts.canvas import (
    EventAction,
    Handle2D,
    PointerEvent2D,
    Polyline2D,
    Text2D,
)
from bandscope.contracts.data import DataKind
from bandscope.contracts.services import (
    CORE_CANVAS,
    CORE_DATA,
    CORE_WORKSPACE,
    EXT_CANVAS_TEST_SURFACES,
)
from bandscope.core.path_slice import (
    PathNode,
    PathSegmentStyle,
    PathSliceModel,
    common_segment_values,
    draft_nodes,
    write_draft,
)
from bandscope.kernel.lifecycle import KernelRuntime

from tests.integration._v2_slice_support import write_synthetic_4d
from tests.builtin.test_slicing_axis import (
    _CancelToken,
    _PagesPlugin,
    ensure_app,
    process_events,
)


def _manual_bilinear(volume, x, y):
    arr = np.asarray(volume, dtype=np.float64)
    nx, ny = int(arr.shape[0]), int(arr.shape[1])
    x = float(np.clip(float(x), 0.0, nx - 1))
    y = float(np.clip(float(y), 0.0, ny - 1))
    x0, y0 = int(np.floor(x)), int(np.floor(y))
    x1, y1 = min(x0 + 1, nx - 1), min(y0 + 1, ny - 1)
    fx, fy = x - x0, y - y0
    return (
        (1.0 - fx) * (1.0 - fy) * arr[x0, y0]
        + fx * (1.0 - fy) * arr[x1, y0]
        + (1.0 - fx) * fy * arr[x0, y1]
        + fx * fy * arr[x1, y1]
    )


def _manual_segment_samples(fixture, volume, start, end, thickness=0.0):
    kx = np.asarray(fixture["kx"], dtype=np.float64)
    ky = np.asarray(fixture["ky"], dtype=np.float64)
    ix = np.arange(kx.size, dtype=np.float64)
    iy = np.arange(ky.size, dtype=np.float64)
    p0 = np.array([np.interp(start[0], ix, kx), np.interp(start[1], iy, ky)])
    p1 = np.array([np.interp(end[0], ix, kx), np.interp(end[1], iy, ky)])
    length = float(np.hypot(*(p1 - p0)))
    steps = []
    for values in (kx, ky):
        differences = np.abs(np.diff(values))
        differences = differences[differences > 0]
        if differences.size:
            steps.append(float(np.median(differences)))
    spacing = min(steps)
    count = max(2, int(math.ceil(length / spacing)) + 1)
    t = np.linspace(0.0, 1.0, count)
    direction = (p1 - p0) / length
    normal = np.array([-direction[1], direction[0]])
    offset_count = max(1, int(math.ceil(float(thickness) / spacing)) + 1)
    offsets = np.linspace(-float(thickness) / 2.0, float(thickness) / 2.0, offset_count)
    samples = []
    for offset in offsets:
        physical = p0[None, :] + t[:, None] * (p1 - p0)[None, :] + float(offset) * normal[None, :]
        columns = []
        for px, py in physical:
            lx = float(np.interp(px, kx, ix))
            ly = float(np.interp(py, ky, iy))
            columns.append(_manual_bilinear(volume, lx, ly))
        samples.append(np.stack(columns, axis=0))
    return np.mean(np.stack(samples, axis=0), axis=0)


class SlicingPathTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="bandscope-slicing-path-")
        self.tmp_root = Path(self._tmp.name)
        self.runtime = None
        self.window = None
        self._surfaces = []

    def tearDown(self):
        for surface in list(self._surfaces):
            try:
                surface.close()
            except Exception:
                pass
        self._surfaces = []
        if self.runtime is not None:
            try:
                self.runtime.shutdown()
            except Exception:
                pass
            self.runtime = None
        process_events(self.app, rounds=3)
        self._tmp.cleanup()

    def boot(self, *, window: bool = True):
        data_root = self.tmp_root / "data"
        settings_dir = data_root / "settings"
        settings_dir.mkdir(parents=True, exist_ok=True)
        derived = self.tmp_root / "derived"
        (settings_dir / "builtin.data.json").write_text(
            json.dumps({"derived_root": str(derived)}), encoding="utf-8"
        )
        runtime = KernelRuntime(data_root=data_root)
        receipt = runtime.boot()
        self.runtime = runtime
        self.assertTrue(receipt.ok, receipt.to_dict())
        instance = runtime.active_instance("builtin.slicing")
        self.assertIsNotNone(instance)
        self.plugin = instance.plugin
        self.slice_ctx = instance.context
        workspace = runtime.services.lookup(CORE_WORKSPACE)
        data = runtime.services.lookup(CORE_DATA)
        canvas = runtime.services.lookup(CORE_CANVAS)
        shell = runtime.services.lookup("core.shell")
        pages_instance = runtime.activate_plugin_object(
            _PagesPlugin(),
            plugin_id="test.slicing_pages",
            version="2.0.0",
            origin=__import__("bandscope.contracts.plugin", fromlist=["PluginOrigin"]).PluginOrigin.LOCAL_UNSIGNED,
        )
        self.assertTrue(pages_instance.active)
        if window:
            self.window = shell._ensure_window_raw()
            self.assertIsNotNone(self.window)
            self.window.resize(1024, 720)
            self.window.show()
            process_events(self.app)
            self.addCleanup(self._close_window)
        self.workspace = workspace
        self.data = data
        self.canvas = canvas
        self.shell = shell
        return workspace, data, canvas, shell

    def _close_window(self) -> None:
        if self.window is not None:
            try:
                self.window.hide()
                self.window.setParent(None)
                self.window.deleteLater()
            except Exception:
                pass
            self.window = None
            process_events(self.app)

    def _fixture_and_source(self, *, name="path_source.npz", frame_index=0, shape=(4, 3, 5, 4)):
        fixture = write_synthetic_4d(self.tmp_root / name, shape=shape)
        receipt = self.data.load_source(fixture["path"], display_name="合成 4D")
        self.assertTrue(receipt.ok, receipt.message)
        page_receipt = self.workspace.create_page(
            "test.slicing:volume3d",
            source_id=receipt.source_id,
            params={"frame_index": frame_index},
            title="三维来源",
            open_view=False,
            activate=False,
        )
        self.assertTrue(page_receipt.ok, page_receipt.message)
        source = self.workspace.get_page(page_receipt.page_id)
        return fixture, receipt.source_id, source

    def _make_xy_source_page(self, source):
        receipts = self.plugin.runtime.create_axis_slice((2,), source_page=source)
        self.assertEqual(len(receipts), 1)
        receipt = receipts[0]
        self.assertTrue(receipt.ok, receipt.message)
        page = self.workspace.get_page(receipt.page_id)
        self.assertEqual(page.page_kind, "builtin:axis_integral")
        return page, receipt.view_id

    def _surface_for(self, view_id, snapshot, *, e_flipped=False, z_rotated=False):
        provider = None
        for item in self.slice_ctx.contributions(EXT_CANVAS_TEST_SURFACES):
            if getattr(item, "surface_kind", "") == "2d":
                provider = item
                break
        self.assertIsNotNone(provider)
        surface = provider.create(view_id=view_id)
        self._surfaces.append(surface)
        surface.set_map(snapshot, e_flipped=e_flipped, z_rotated=z_rotated)
        return surface

    def _press_event(self, view_id, page_id, physical, *, phase="press", **extra):
        data = {"view_id": view_id, "page_id": page_id, "phase": phase, "button": "left",
                "modifiers": frozenset(), "viewport_xy": (0.0, 0.0), "data_xy": physical,
                "in_axes": True, "pixel_tolerance_data": (0.0, 0.0)}
        data.update(extra)
        return PointerEvent2D(**data)

    # ------------------------------------------------------------------ 选点/预览/约束
    def test_path_tool_lands_nodes_preview_close_rename_and_limits(self):
        workspace, data, canvas, _shell = self.boot(window=True)
        fixture, _source_id, source = self._fixture_and_source()
        page, view_id = self._make_xy_source_page(source)
        proxy_canvas = self.slice_ctx.get_service(CORE_CANVAS)
        self.assertTrue(proxy_canvas.activate_tool(view_id, "builtin.slicing:path_slice_tool"))
        self.assertIs(canvas.active_tool(view_id), self.plugin.tool)
        snapshot = self.plugin.axis_provider.compute_render_model(page, data, _CancelToken())
        surface = self._surface_for(view_id, snapshot)
        surface.set_active_tool(self.plugin.tool)
        # 经真实 2D 映射器落点：物理 (-1.6, 0) -> 逻辑 (0, 1)，(1.6, 0) -> 逻辑 (3, 1)。
        for physical in ((-1.6, 0.0), (1.6, 0.0)):
            vp = surface.map_data_to_viewport(*physical)
            self.assertIsNotNone(vp)
            press = PointerEvent2D(
                view_id=view_id, page_id=page.page_id, phase="press", button="left",
                modifiers=frozenset(), viewport_xy=vp, data_xy=None, in_axes=True,
                pixel_tolerance_data=(0.0, 0.0),
            )
            self.assertIs(surface.dispatch_pointer(press), EventAction.CONSUME)
            self.assertTrue(surface.camera_locked)
            release = PointerEvent2D(
                view_id=view_id, page_id=page.page_id, phase="release", button="left",
                modifiers=frozenset(), viewport_xy=vp, data_xy=None, in_axes=True,
                pixel_tolerance_data=(0.0, 0.0),
            )
            surface.dispatch_pointer(release)
            self.assertFalse(surface.camera_locked)
        params = workspace.get_page(page.page_id).provenance["params"]
        nodes = draft_nodes(params)
        self.assertEqual(len(nodes), 2)
        self.assertAlmostEqual(nodes[0].x, 0.0, places=5)
        self.assertAlmostEqual(nodes[0].y, 1.0, places=5)
        self.assertAlmostEqual(nodes[1].x, 3.0, places=5)
        self.assertAlmostEqual(nodes[1].y, 1.0, places=5)
        self.assertEqual([n.label for n in nodes], ["P1", "P2"])
        # 草稿预览经公开叠加层句柄可读：折线 + 手柄 + 点名。
        items = self.plugin.runtime.preview_items(view_id)
        kinds = {type(item).__name__ for item in items}
        self.assertTrue({"Polyline2D", "Handle2D", "Text2D"}.issubset(kinds), kinds)
        polyline = next(item for item in items if isinstance(item, Polyline2D))
        self.assertEqual(len(polyline.points), 2)
        self.assertTrue(all(isinstance(item, (Polyline2D, Handle2D, Text2D)) for item in items))
        # 双击节点不落新点，发出改名请求。
        before = len(draft_nodes(params))
        vp = surface.map_data_to_viewport(-1.6, 0.0)
        double = PointerEvent2D(
            view_id=view_id, page_id=page.page_id, phase="double_click", button="left",
            modifiers=frozenset(), viewport_xy=vp, data_xy=None, in_axes=True,
            pixel_tolerance_data=(0.0, 0.0),
        )
        self.assertIs(surface.dispatch_pointer(double), EventAction.CONSUME)
        self.assertEqual(len(draft_nodes(params)), before)
        self.assertTrue(self.plugin.runtime.rename_requests)
        last_request = self.plugin.runtime.rename_requests[-1]
        self.assertEqual(last_request["index"], 0)
        self.assertEqual(last_request["label"], "P1")
        # 点击首节点闭合路径：追加回到起点的节点。
        close_event = self._press_event(view_id, page.page_id, (-1.6, 0.0))
        self.assertIs(self.plugin.tool.on_pointer_event(close_event), EventAction.CONSUME)
        closed_nodes = draft_nodes(workspace.get_page(page.page_id).provenance["params"])
        self.assertEqual(len(closed_nodes), 3)
        self.assertAlmostEqual(closed_nodes[-1].x, closed_nodes[0].x, places=5)
        self.assertAlmostEqual(closed_nodes[-1].y, closed_nodes[0].y, places=5)
        # 取消/停用清理临时草稿预览，但页面草稿节点保留，重新激活可恢复预览。
        surface.cancel_active_tool("esc")
        self.assertEqual(tuple(self.plugin.runtime.preview_items(view_id)), ())
        self.assertEqual(len(draft_nodes(workspace.get_page(page.page_id).provenance["params"])), 3)
        surface.set_active_tool(self.plugin.tool)
        self.assertTrue(self.plugin.runtime.preview_items(view_id))
        # 工具互斥：激活另一工具抢占本工具并清理预览。
        class _OtherTool:
            tool_id = "test.slicing:other"
            exclusivity_group = "pointer_tool"
            def __init__(self):
                self.deactivated = []
            def on_activate(self, view_id):
                return None
            def on_deactivate(self, view_id, reason="preempted"):
                self.deactivated.append((view_id, reason))
            def on_pointer_event(self, event):
                return EventAction.PASS_THROUGH
        other = _OtherTool()
        surface.set_active_tool(other)
        self.assertIs(surface.active_tool, other)
        self.assertEqual(tuple(self.plugin.runtime.preview_items(view_id)), ())
        topics = [topic for topic, _payload in self.plugin.runtime.published_events]
        self.assertIn("builtin.slicing.path_selection_stopped", topics)

    def test_max_64_nodes_limit_and_draft_limit_event(self):
        workspace, _data, _canvas, _shell = self.boot(window=False)
        _fixture, _sid, source = self._fixture_and_source()
        page, view_id = self._make_xy_source_page(source)
        params = workspace.get_page(page.page_id).provenance["params"]
        write_draft(params, [])
        for index in range(64):
            physical = (-1.5 + 3.0 * index / 63.0, -1.9)
            action = self.plugin.tool.on_pointer_event(
                self._press_event(view_id, page.page_id, physical)
            )
            self.assertIs(action, EventAction.CONSUME, index)
        self.assertEqual(len(draft_nodes(params)), 64)
        self.plugin.tool.on_pointer_event(self._press_event(view_id, page.page_id, (0.0, 1.9)))
        self.assertEqual(len(draft_nodes(params)), 64)
        topics = [topic for topic, _payload in self.plugin.runtime.published_events]
        self.assertIn("builtin.slicing.draft_limit_reached", topics)

    # ------------------------------------------------------------------ 生成页面 / 采样 / 增厚平均
    def test_generate_path_page_sampling_and_thickness_average(self):
        workspace, data, canvas, _shell = self.boot(window=True)
        fixture, _source_id, source = self._fixture_and_source(name="path_generate.npz")
        page, view_id = self._make_xy_source_page(source)
        self.assertIsNotNone(view_id)
        params = workspace.get_page(page.page_id).provenance["params"]
        write_draft(params, [PathNode(0, 1, "P1"), PathNode(3, 1, "P2")])
        receipt = self.plugin.runtime.generate_path_slice()
        self.assertIsNotNone(receipt)
        self.assertTrue(receipt.ok, receipt.message)
        path_page = workspace.get_page(receipt.page_id)
        self.assertEqual(path_page.page_kind, "builtin:path_slice")
        self.assertEqual(path_page.owner_plugin_id, "builtin.slicing")
        self.assertEqual(workspace.active_page().page_id, path_page.page_id)
        path_params = path_page.provenance["params"]
        self.assertEqual(len(draft_nodes(params)), 0, "生成后来源页草稿应清空")
        self.assertEqual(len(path_params["path_nodes"]), 2)
        self.assertEqual(len(path_params["path_segments"]), 1)
        provider = self.plugin.path_provider
        path_view_id = receipt.view_id
        self.assertIsNotNone(path_view_id)
        sample, model = provider.latest(path_page.page_id)
        if sample is None:
            snapshot = provider.compute_render_model(path_page, data, _CancelToken())
            sample, model = provider.latest(path_page.page_id)
        self.assertIsNotNone(sample)
        volume = fixture["data"][..., 0]
        # 物理坐标轴（Å⁻¹）下按步长采样中心线：与独立双线性参考一致。
        expected = _manual_segment_samples(fixture, volume, (0, 1), (3, 1), thickness=0.0)
        np.testing.assert_allclose(np.asarray(sample.intensity), expected, atol=1e-5)
        self.assertEqual(sample.k.shape[0], 4)
        self.assertAlmostEqual(float(sample.k[0]), 0.0, places=9)
        self.assertAlmostEqual(float(sample.k[-1]), 3.2, places=6)
        self.assertEqual(sample.energy.shape, (5,))
        snapshot = provider.compute_render_model(path_page, data, _CancelToken())
        self.assertEqual(snapshot.kind, DataKind.MAP_2D)
        self.assertEqual(tuple(axis.role for axis in snapshot.axes), ("K", "E"))
        self.assertEqual(snapshot.array.shape, (5, 4))
        np.testing.assert_allclose(snapshot.array, expected.T, atol=1e-5)
        self.assertEqual(sample.calibration.unit, "Å⁻¹")
        self.assertTrue(sample.calibration.calibrated)
        # 增厚 2 Å⁻¹ → 法向 3 个偏移采样平均；经公开工作区刷新桥触发重算。
        initial_calls = len(provider.compute_calls)
        path_params["path_segments"][0]["thickness"] = 2.0
        renamed = workspace.rename_page(path_page.page_id, path_page.title)
        self.assertTrue(renamed.ok, renamed.message)
        process_events(self.app, rounds=2)
        self.assertGreater(len(provider.compute_calls), initial_calls)
        sample_thick, _model = provider.latest(path_page.page_id)
        expected_thick = _manual_segment_samples(fixture, volume, (0, 1), (3, 1), thickness=2.0)
        np.testing.assert_allclose(np.asarray(sample_thick.intensity), expected_thick, atol=1e-5)
        self.assertAlmostEqual(sample_thick.segments[0].thickness, 2.0)
        # 路径页面型校验：1 个节点/相邻重合点时拒绝计算。
        invalid = PathSliceModel(nodes=[PathNode(0, 1, "P1")], segments=[])
        self.assertRaises(ValueError, invalid.validate)

    def test_generate_rejects_fewer_than_two_and_more_than_64_nodes(self):
        workspace, _data, _canvas, _shell = self.boot(window=False)
        _fixture, _sid, source = self._fixture_and_source(name="path_limits.npz")
        page, _view_id = self._make_xy_source_page(source)
        params = workspace.get_page(page.page_id).provenance["params"]
        before_pages = len(tuple(workspace.list_pages()))
        write_draft(params, [PathNode(0, 1, "P1")])
        self.assertIsNone(self.plugin.runtime.generate_path_slice())
        too_many = [PathNode(i * 0.05, 1.0, f"P{i + 1}") for i in range(65)]
        write_draft(params, too_many)
        self.assertIsNone(self.plugin.runtime.generate_path_slice())
        self.assertEqual(len(tuple(workspace.list_pages())), before_pages)

    def test_crop_mask_excludes_outside_samples_from_path_result(self):
        workspace, data, _canvas, _shell = self.boot(window=False)
        fixture, source_id, source = self._fixture_and_source(name="path_crop.npz")
        model = PathSliceModel(
            nodes=[PathNode(0, 1, "P1"), PathNode(3, 1, "P2")],
            segments=[PathSegmentStyle()],
            selected=[0],
        )
        params = {}
        model.write_params(params)
        params["path_source"] = {
            "source_page_id": source.page_id,
            "frame_index": 0,
            "crop_bounds": [0, 1, 0, 2, 0, 4],
        }
        receipt = workspace.create_page(
            "builtin:path_slice",
            source_id=source_id,
            parent_page_id=source.page_id,
            params=params,
            title="裁剪路径切片",
        )
        self.assertTrue(receipt.ok, receipt.message)
        page = workspace.get_page(receipt.page_id)
        snapshot = self.plugin.path_provider.compute_render_model(page, data, _CancelToken())
        array = np.asarray(snapshot.array)
        volume = fixture["data"][..., 0]
        # 第 0 列恰在 X 索引 0（裁剪内）→ 精确等于来源样本。
        np.testing.assert_allclose(array[:, 0], volume[0, 1, :], atol=1e-5)
        # 第 1 列仍在裁剪范围内（X≈0.89），有限；第 2、3 列落在裁剪外 → NaN。
        self.assertTrue(np.all(np.isfinite(array[:, 1])), array)
        self.assertTrue(np.all(np.isnan(array[:, 2:])), array)

    def test_export_payload_uses_full_energy_range_and_path_metadata(self):
        workspace, data, _canvas, _shell = self.boot(window=False)
        fixture, _source_id, source = self._fixture_and_source(name="path_export.npz")
        page, _view_id = self._make_xy_source_page(source)
        params = workspace.get_page(page.page_id).provenance["params"]
        write_draft(params, [PathNode(0, 1, "Γ"), PathNode(3, 1, "K")])
        receipt = self.plugin.runtime.generate_path_slice()
        self.assertIsNotNone(receipt)
        self.assertTrue(receipt.ok, receipt.message)
        path_page = workspace.get_page(receipt.page_id)
        provider = self.plugin.path_provider
        snapshot = provider.compute_render_model(path_page, data, _CancelToken())
        payload = provider.export_payload(path_page, "npz", data)
        self.assertEqual(payload.format_id, "npz")
        self.assertTrue(payload.suggested_filename.endswith(".npz"))
        with np.load(io.BytesIO(payload.data)) as archive:
            np.testing.assert_allclose(archive["E"], fixture["E"], atol=1e-6)
            self.assertEqual(archive["E"].shape, fixture["E"].shape)
            np.testing.assert_array_equal(archive["path_node_names"], ["Γ", "K"])
            self.assertEqual(archive["intensity"].shape, snapshot.array.T.shape)
            np.testing.assert_allclose(archive["intensity"], snapshot.array.T, atol=1e-6)
            np.testing.assert_allclose(archive["k"], snapshot.axes[0].values, atol=1e-6)

    def test_time_range_change_reuses_path_nodes_and_switches_source_frame(self):
        workspace, data, _canvas, _shell = self.boot(window=False)
        fixture, _source_id, source = self._fixture_and_source(name="path_time.npz")
        page, _view_id = self._make_xy_source_page(source)
        params = workspace.get_page(page.page_id).provenance["params"]
        write_draft(params, [PathNode(0, 1, "Γ"), PathNode(3, 1, "K")])
        receipt = self.plugin.runtime.generate_path_slice()
        self.assertIsNotNone(receipt)
        self.assertTrue(receipt.ok, receipt.message)
        path_page = workspace.get_page(receipt.page_id)
        provider = self.plugin.path_provider
        initial = provider.compute_render_model(path_page, data, _CancelToken())
        initial_volume = fixture["data"][..., 0]
        frame_one_volume = fixture["data"][..., 1]
        expected_initial = _manual_segment_samples(
            fixture, initial_volume, (0, 1), (3, 1), thickness=0.0
        )
        np.testing.assert_allclose(initial.array.T, expected_initial, atol=1e-5)
        updated = workspace.update_page_params(path_page.page_id, {"time_range": [1, 1]})
        self.assertTrue(updated.ok, updated.message)
        latest = workspace.get_page(path_page.page_id)
        changed = provider.compute_render_model(latest, data, _CancelToken())
        expected_frame_one = _manual_segment_samples(
            fixture, frame_one_volume, (0, 1), (3, 1), thickness=0.0
        )
        np.testing.assert_allclose(changed.array.T, expected_frame_one, atol=1e-5)
        self.assertFalse(np.allclose(changed.array.T, expected_initial, atol=1e-4))
        self.assertEqual(changed.metadata["aggregation"], "time_interval_sum")
        self.assertEqual(changed.metadata["time_range"], [1, 1])
        self.assertEqual(
            [node["label"] for node in latest.provenance["params"]["path_nodes"]],
            ["Γ", "K"],
        )
        self.assertEqual(
            [node["label"] for node in latest.provenance["params"]["path_nodes"]],
            [node["label"] for node in path_page.provenance["params"]["path_nodes"]],
        )

    # ------------------------------------------------------------------ 底条 / 旋转落点
    def test_bottom_strip_state_signals_and_visibility(self):
        workspace, data, _canvas, _shell = self.boot(window=True)
        fixture, _sid, source = self._fixture_and_source(name="path_strip.npz")
        from bandscope.builtin.slicing.path_slice_controls import PathSegmentBar
        slot_host = self.window.slot_host("canvas.bottom_bar")
        self.assertIsNotNone(slot_host)
        bars = list(self.window.findChildren(PathSegmentBar))
        self.assertTrue(bars, "外壳槽位应已挂载路径底条")
        bar = self.plugin.runtime._strip
        self.assertIsInstance(bar, PathSegmentBar)
        self.assertIn(bar, bars)
        self.assertEqual(bar.objectName(), "path_segment_bar")
        self.assertTrue(bar.isHidden(), "非路径页时底条应隐藏")
        page, _view_id = self._make_xy_source_page(source)
        params = workspace.get_page(page.page_id).provenance["params"]
        write_draft(params, [PathNode(0, 1, "P1"), PathNode(3, 1, "P2")])
        receipt = self.plugin.runtime.generate_path_slice()
        self.assertIsNotNone(receipt)
        path_page = workspace.get_page(receipt.page_id)
        self.assertFalse(bar.isHidden(), "路径页激活时底条应显示")
        self.assertIn("1", bar.selection_label.text())
        self.assertEqual(bar.unit_label.text(), "Å⁻¹")
        self.assertAlmostEqual(float(bar.thickness.value()), 0.0)
        path_params = path_page.provenance["params"]
        # 底条信号：选段 / 增厚 / 视口滚动。
        bar.selection_changed.emit([0])
        self.assertEqual(path_params["path_selected_segments"], [0])
        path_params["path_viewport"] = [0.0, 2.0]
        bar.viewport_start_changed.emit(0.25)
        self.assertEqual(len(path_params["path_viewport"]), 2)
        # 全长 3.2，当前宽度 2 → 起点 = 0.25 * (3.2 - 2.0) = 0.3。
        self.assertAlmostEqual(path_params["path_viewport"][0], 0.3, places=6)
        self.assertAlmostEqual(path_params["path_viewport"][1], 2.3, places=6)
        provider = self.plugin.path_provider
        calls_before = len(provider.compute_calls)
        bar.thickness_changed.emit(1.5)
        self.assertAlmostEqual(path_params["path_segments"][0]["thickness"], 1.5)
        self.assertGreater(len(provider.compute_calls), calls_before)
        self.assertAlmostEqual(float(bar.thickness.value()), 1.5, places=4)
        # 切换到来源页后底条隐藏。
        workspace.activate_page(page.page_id)
        self.plugin.runtime.sync_strip()
        self.assertTrue(bar.isHidden())
        del fixture

    def test_rotation_and_e_flip_do_not_move_landed_nodes(self):
        workspace, data, _canvas, _shell = self.boot(window=True)
        _fixture, _sid, source = self._fixture_and_source(name="path_rotation.npz")
        page, view_id = self._make_xy_source_page(source)
        params = workspace.get_page(page.page_id).provenance["params"]
        write_draft(params, [])
        snapshot = self.plugin.axis_provider.compute_render_model(page, data, _CancelToken())
        surface = self._surface_for(view_id, snapshot, e_flipped=True, z_rotated=True)
        surface.set_active_tool(self.plugin.tool)
        for physical in ((-0.4, 0.0), (0.4, 0.0)):
            vp = surface.map_data_to_viewport(*physical)
            self.assertIsNotNone(vp)
            event = PointerEvent2D(
                view_id=view_id, page_id=page.page_id, phase="press", button="left",
                modifiers=frozenset(), viewport_xy=vp, data_xy=None, in_axes=True,
                pixel_tolerance_data=(0.0, 0.0),
            )
            self.assertIs(surface.dispatch_pointer(event), EventAction.CONSUME)
        nodes = draft_nodes(workspace.get_page(page.page_id).provenance["params"])
        self.assertEqual(len(nodes), 2)
        self.assertAlmostEqual(nodes[0].x, 1.0, places=5)
        self.assertAlmostEqual(nodes[0].y, 1.0, places=5)
        self.assertAlmostEqual(nodes[1].x, 2.0, places=5)
        self.assertAlmostEqual(nodes[1].y, 1.0, places=5)
        # 旋转不改变已落点：再次以未旋转视图落点应命中同一节点（不新增）。
        unrotated = self._surface_for(view_id, snapshot)
        unrotated.set_active_tool(self.plugin.tool)
        # 重新落点第二个点相同物理坐标 → 命中已有节点，不新增。
        vp = unrotated.map_data_to_viewport(0.4, 0.0)
        event = PointerEvent2D(
            view_id=view_id, page_id=page.page_id, phase="press", button="left",
            modifiers=frozenset(), viewport_xy=vp, data_xy=None, in_axes=True,
            pixel_tolerance_data=(0.0, 0.0),
        )
        unrotated.dispatch_pointer(event)
        self.assertEqual(
            len(draft_nodes(workspace.get_page(page.page_id).provenance["params"])), 2
        )

    def test_path_provider_consumes_crop_chain_display_state_and_enhancement(self):
        from bandscope.core.crop_model import CropSelection
        from bandscope.core.display_style import new_display_style

        workspace, data, _canvas, _shell = self.boot(window=False)
        _fixture, _sid, source = self._fixture_and_source(name="path_wiring.npz")
        page, _view_id = self._make_xy_source_page(source)
        params = workspace.get_page(page.page_id).provenance["params"]
        write_draft(params, [PathNode(0, 1, "P1"), PathNode(3, 1, "P2")])
        receipt = self.plugin.runtime.generate_path_slice()
        self.assertIsNotNone(receipt)
        self.assertTrue(receipt.ok, receipt.message)
        path_page = workspace.get_page(receipt.page_id)
        provider = self.plugin.path_provider
        initial = provider.compute_render_model(path_page, data, _CancelToken())
        k_values = np.asarray(initial.axes[0].values, dtype=np.float64)
        e_values = np.asarray(initial.axes[1].values, dtype=np.float64)
        k_low = float(np.min(k_values))
        k_high = float(k_low + (np.max(k_values) - k_low) * 0.5)
        e_low = float(np.min(e_values))
        e_high = float(e_low + (np.max(e_values) - e_low) * 0.6)
        crop_region = CropSelection(
            "2d", ("K", "E"), (k_low, k_high, e_low, e_high)
        )
        style = new_display_style(
            levels=(15.0, 55.0, 85.0), opacity_points=[[0.0, 0.0], [1.0, 1.0]]
        )
        style["opacity"]["interpolation"] = "linear"
        enhancement_region = {
            "region_id": "rk",
            "name": "K1",
            "label": "K1",
            "view": "2d",
            "axes": ("K", "E"),
            "bounds": (0.0, float(k_values.size - 1), 0.0, float(e_values.size - 1)),
            "enabled": True,
            "style": style,
            "projection_visible": True,
        }
        updated = workspace.update_page_params(
            receipt.page_id,
            {
                "crop_regions": [crop_region.to_dict()],
                "display_style": style,
                "colormap": "cividis",
                "local_enhancement": {
                    "background": style,
                    "regions": [enhancement_region],
                    "revision": 1,
                    "common": False,
                },
            },
        )
        self.assertTrue(updated.ok, updated.message)
        latest = workspace.get_page(receipt.page_id)
        snapshot = provider.compute_render_model(latest, data, _CancelToken())
        self.assertLess(snapshot.array.shape[0], initial.array.shape[0])
        self.assertLess(snapshot.array.shape[1], initial.array.shape[1])
        self.assertEqual(snapshot.metadata["colormap"], "cividis")
        self.assertEqual(snapshot.metadata["display_style"]["levels"], (15.0, 55.0, 85.0))
        self.assertEqual(snapshot.metadata["crop_regions_applied"], 1)
        fields = snapshot.metadata["enhancement"]
        self.assertTrue(fields["active"])
        self.assertEqual(tuple(fields["color"].shape), tuple(snapshot.array.shape))
        self.assertEqual(tuple(fields["alpha"].shape), tuple(snapshot.array.shape))

    # ------------------------------------------------------------------ 右键菜单 / 撤销清除 / 改名接线
    def test_context_menu_contributions_undo_clear_and_path_annotations(self):
        from PyQt5.QtWidgets import QAction

        from bandscope.builtin.slicing.common import (
            SLOT_CTX_CLEAR_PATH,
            SLOT_CTX_EXIT_PATH_SELECTION,
            SLOT_CTX_GENERATE_PATH,
            SLOT_CTX_PATH_SHOW_GUIDES,
            SLOT_CTX_PATH_SHOW_LABELS,
            SLOT_CTX_UNDO_PATH,
        )
        from bandscope.contracts.services import EXT_UI_SLOTS

        workspace, _data, _canvas, _shell = self.boot(window=False)
        _fixture, _source_id, source = self._fixture_and_source(name="path_menu.npz")
        page, view_id = self._make_xy_source_page(source)
        self.assertIsNotNone(view_id)
        items = {
            item.item_id: item
            for item in self.slice_ctx.contributions(EXT_UI_SLOTS)
            if getattr(item, "slot_id", "") == "canvas.context_menu"
            and str(getattr(item, "item_id", "")).startswith("builtin.slicing:")
        }
        self.assertEqual(
            set(items),
            {
                SLOT_CTX_GENERATE_PATH,
                SLOT_CTX_UNDO_PATH,
                SLOT_CTX_CLEAR_PATH,
                SLOT_CTX_EXIT_PATH_SELECTION,
                SLOT_CTX_PATH_SHOW_GUIDES,
                SLOT_CTX_PATH_SHOW_LABELS,
            },
        )
        for item in items.values():
            self.assertEqual(item.slot_id, "canvas.context_menu")
            self.assertIsNotNone(item.anchor)
            self.assertEqual(item.anchor.relative_to, "anchor:ctx.selection")
            self.assertIsNotNone(item.action_factory)
            self.assertIsNone(getattr(item.action_factory, "__self__", None))
            self.assertIsNone(getattr(item.action_factory, "__closure__", None))
        factories = {
            item_id: item.action_factory for item_id, item in items.items()
        }

        def make_action(item_id):
            return factories[item_id](self.slice_ctx)

        # 未开启路径选点工具时，草稿菜单动作工厂不产出菜单项。
        self.assertIsNone(make_action(SLOT_CTX_UNDO_PATH))
        self.assertIsNone(make_action(SLOT_CTX_GENERATE_PATH))
        proxy_canvas = self.slice_ctx.get_service(CORE_CANVAS)
        self.assertTrue(proxy_canvas.activate_tool(view_id, "builtin.slicing:path_slice_tool"))
        self.assertTrue(self.plugin.runtime.path_tool_active())
        undo = make_action(SLOT_CTX_UNDO_PATH)
        clear = make_action(SLOT_CTX_CLEAR_PATH)
        generate = make_action(SLOT_CTX_GENERATE_PATH)
        exit_action = make_action(SLOT_CTX_EXIT_PATH_SELECTION)
        self.assertIsInstance(undo, QAction)
        self.assertEqual(undo.text(), "撤销上一点")
        self.assertFalse(undo.isEnabled())
        self.assertEqual(clear.text(), "清除所有选点")
        self.assertFalse(clear.isEnabled())
        self.assertEqual(generate.text(), "生成路径切片")
        self.assertFalse(generate.isEnabled())
        self.assertEqual(exit_action.text(), "退出选点")
        self.assertIsNone(make_action(SLOT_CTX_PATH_SHOW_GUIDES))
        # 写回三点草稿：生成可用、撤销弹出末点。
        workspace.update_page_params(
            page.page_id,
            {
                "_path_draft": [
                    PathNode(0, 1, "P1").to_mapping(),
                    PathNode(2, 1, "P2").to_mapping(),
                    PathNode(2, 2, "P3").to_mapping(),
                ]
            },
            recompute=False,
        )
        self.assertTrue(make_action(SLOT_CTX_GENERATE_PATH).isEnabled())
        menu = self.shell.build_context_menu("canvas.context_menu")
        try:
            texts = {action.text() for action in menu.actions() if action.text()}
            self.assertTrue(
                {"生成路径切片", "撤销上一点", "清除所有选点", "退出选点"}.issubset(texts),
                texts,
            )
        finally:
            menu.deleteLater()
        undo = make_action(SLOT_CTX_UNDO_PATH)
        self.assertTrue(undo.isEnabled())
        undo.trigger()
        nodes = draft_nodes(workspace.get_page(page.page_id).provenance["params"])
        self.assertEqual([node.label for node in nodes], ["P1", "P2"])
        self.assertTrue(make_action(SLOT_CTX_UNDO_PATH).isEnabled())
        clear = make_action(SLOT_CTX_CLEAR_PATH)
        self.assertTrue(clear.isEnabled())
        clear.trigger()
        self.assertEqual(
            draft_nodes(workspace.get_page(page.page_id).provenance["params"]), []
        )
        self.assertEqual(self.plugin.runtime.undo_last(page), False)
        # 有效草稿经右键动作生成路径页并激活；路径页提供标注开关。
        workspace.update_page_params(
            page.page_id,
            {
                "_path_draft": [
                    PathNode(0, 1, "P1").to_mapping(),
                    PathNode(2, 1, "P2").to_mapping(),
                ]
            },
            recompute=False,
        )
        generate_action = make_action(SLOT_CTX_GENERATE_PATH)
        self.assertIsNotNone(generate_action)
        generate_action.trigger()
        process_events(self.app, rounds=2)
        active = workspace.active_page()
        self.assertIsNotNone(active)
        self.assertEqual(active.page_kind, "builtin:path_slice")
        self.assertIsNone(make_action(SLOT_CTX_UNDO_PATH))
        menu = self.shell.build_context_menu("canvas.context_menu")
        try:
            texts = {action.text() for action in menu.actions() if action.text()}
            self.assertIn("显示竖虚线", texts)
            self.assertIn("显示点名", texts)
        finally:
            menu.deleteLater()
        guides = make_action(SLOT_CTX_PATH_SHOW_GUIDES)
        labels = make_action(SLOT_CTX_PATH_SHOW_LABELS)
        self.assertIsInstance(guides, QAction)
        self.assertTrue(guides.isCheckable())
        self.assertTrue(guides.isChecked())
        self.assertIsInstance(labels, QAction)
        self.assertTrue(labels.isChecked())
        guides.trigger()
        params = workspace.get_page(active.page_id).provenance["params"]
        self.assertFalse(params["path_show_guides"])
        self.assertTrue(params["path_show_labels"])
        labels.trigger()
        params = workspace.get_page(active.page_id).provenance["params"]
        self.assertFalse(params["path_show_labels"])

    def test_rename_dialog_is_wired_to_draft_nodes(self):
        workspace, _data, _canvas, _shell = self.boot(window=False)
        _fixture, _source_id, source = self._fixture_and_source(name="path_rename.npz")
        page, _view_id = self._make_xy_source_page(source)
        workspace.update_page_params(
            page.page_id,
            {
                "_path_draft": [
                    PathNode(0, 1, "P1").to_mapping(),
                    PathNode(2, 1, "P2").to_mapping(),
                ]
            },
            recompute=False,
        )
        latest = workspace.get_page(page.page_id)
        dialog = self.plugin.runtime.request_node_rename(latest, 0, "P1")
        self.assertIsNotNone(dialog)
        self.assertTrue(callable(getattr(dialog, "node_name", None)))
        self.assertTrue(hasattr(dialog, "edit"))
        self.assertTrue(self.plugin.runtime.rename_requests)
        self.assertEqual(self.plugin.runtime.rename_requests[-1]["index"], 0)
        self.assertEqual(self.plugin.runtime.rename_requests[-1]["label"], "P1")
        dialog.edit.setText("起点")
        dialog._accept_name()
        process_events(self.app, rounds=2)
        nodes = draft_nodes(workspace.get_page(page.page_id).provenance["params"])
        self.assertEqual([node.label for node in nodes], ["起点", "P2"])
        self.assertIsNone(self.plugin.runtime._rename_dialog)
        # 空名称在对话框层被拒绝，不改写草稿；取消同样不落地。
        dialog2 = self.plugin.runtime.open_rename_dialog(latest, 1, "P2")
        self.assertIsNotNone(dialog2)
        dialog2.edit.setText("   ")
        dialog2._accept_name()
        self.assertEqual(
            [node.label for node in draft_nodes(workspace.get_page(page.page_id).provenance["params"])],
            ["起点", "P2"],
        )
        dialog2.edit.setText("终点")
        dialog2.reject()
        process_events(self.app, rounds=2)
        self.assertEqual(
            [node.label for node in draft_nodes(workspace.get_page(page.page_id).provenance["params"])],
            ["起点", "P2"],
        )
        self.assertIsNone(self.plugin.runtime._rename_dialog)

    # ------------------------------------------------------------------ 分段显示目标与显示控件路由
    def test_path_display_target_routes_segments_and_render_model_applies_them(self):
        from bandscope.builtin.display_controls.entry import STATE_SERVICE_ID
        from bandscope.core.display_target import DisplayTarget

        workspace, data, _canvas, _shell = self.boot(window=False)
        _fixture, _source_id, source = self._fixture_and_source(name="path_target.npz")
        page_xy, _view_id = self._make_xy_source_page(source)
        workspace.update_page_params(
            page_xy.page_id,
            {
                "_path_draft": [
                    PathNode(0, 1, "P1").to_mapping(),
                    PathNode(2, 1, "P2").to_mapping(),
                    PathNode(2, 2, "P3").to_mapping(),
                ]
            },
            recompute=False,
        )
        receipt = self.plugin.runtime.generate_path_slice()
        self.assertIsNotNone(receipt)
        self.assertTrue(receipt.ok, receipt.message)
        path_page = workspace.get_page(receipt.page_id)
        provider = self.plugin.path_provider
        target = provider.display_target(path_page)
        self.assertIsInstance(target, DisplayTarget)
        self.assertTrue(target.editable)
        self.assertEqual(set(target.writable), {"levels", "colormap_range", "intensity_map"})
        self.assertNotIn("colormap", target.writable)
        self.assertEqual(target.style["levels"], (0.0, 50.0, 100.0))
        self.assertEqual(target.style["colormap_range"], (0.0, 1.0))
        self.assertEqual(target.style["intensity_map"], "线性")
        self.assertEqual(target.mixed, ())
        before = provider.compute_render_model(path_page, data, _CancelToken())
        self.assertEqual(
            tuple(before.metadata["enhancement"]["color"].shape), tuple(before.array.shape)
        )
        self.assertEqual(
            tuple(before.metadata["enhancement"]["alpha"].shape), tuple(before.array.shape)
        )
        sample_before, _model_before = provider.latest(path_page.page_id)
        seg0 = sample_before.segments[0].column_slice
        seg1 = sample_before.segments[1].column_slice
        state = self.runtime.services.lookup(STATE_SERVICE_ID)
        self.assertIsNotNone(state)
        state.set_active(receipt.view_id, path_page.page_id)
        service_target = state.display_target(path_page.page_id)
        self.assertIsNotNone(service_target)
        self.assertEqual(service_target.target_id, target.target_id)
        style = state.set_levels(path_page.page_id, 35.0, 55.0, 85.0)
        self.assertEqual(style["levels"], (35.0, 55.0, 85.0))
        params = workspace.get_page(path_page.page_id).provenance["params"]
        self.assertEqual(params["path_segments"][0]["black"], 35.0)
        self.assertEqual(params["path_segments"][0]["gray"], 55.0)
        self.assertEqual(params["path_segments"][0]["white"], 85.0)
        self.assertEqual(params["path_segments"][1]["black"], 0.0)
        self.assertEqual(params["path_segments"][1]["white"], 100.0)
        self.assertNotIn("display_style", params)
        style = state.set_colormap_range(path_page.page_id, 0.1, 0.7)
        self.assertEqual(style["colormap_range"], (0.1, 0.7))
        params = workspace.get_page(path_page.page_id).provenance["params"]
        self.assertEqual(params["path_segments"][0]["colormap_start"], 0.1)
        self.assertEqual(params["path_segments"][0]["colormap_end"], 0.7)
        self.assertEqual(params["path_segments"][1]["colormap_start"], 0.0)
        self.assertEqual(state.set_colormap(path_page.page_id, "viridis"), "viridis")
        params = workspace.get_page(path_page.page_id).provenance["params"]
        self.assertEqual(params["colormap"], "viridis")
        self.assertNotIn("display_style", params)
        latest = workspace.get_page(path_page.page_id)
        after = provider.compute_render_model(latest, data, _CancelToken())
        self.assertEqual(after.metadata["colormap"], "viridis")
        color_before = np.asarray(before.metadata["enhancement"]["color"], dtype=np.float64)
        color_after = np.asarray(after.metadata["enhancement"]["color"], dtype=np.float64)
        self.assertEqual(color_before.shape, color_after.shape)
        seg0_columns = np.arange(seg0.start, seg0.stop)
        self.assertTrue(
            bool(np.any(np.abs(color_after[:, seg0_columns] - color_before[:, seg0_columns]) > 1e-9))
        )
        seg1_inner = np.arange(seg1.start + 1, seg1.stop) if seg1.start + 1 < seg1.stop else np.array([], dtype=int)
        if seg1_inner.size:
            np.testing.assert_allclose(
                color_after[:, seg1_inner], color_before[:, seg1_inner], atol=1e-12
            )
        alpha_after = np.asarray(after.metadata["enhancement"]["alpha"], dtype=np.float64)
        self.assertTrue(bool(np.all(np.isin(alpha_after, [0.0, 1.0]))))
        # 多选分段：差异字段列为多值；编辑写入全部选中段但不抹平未编辑字段。
        workspace.update_page_params(
            path_page.page_id, {"path_selected_segments": [0, 1]}, recompute=False
        )
        latest2 = workspace.get_page(path_page.page_id)
        target2 = provider.display_target(latest2)
        self.assertTrue(target2.editable)
        self.assertIn("black", target2.mixed)
        state.set_levels(latest2.page_id, 10.0, 60.0, 90.0)
        segments = workspace.get_page(path_page.page_id).provenance["params"]["path_segments"]
        self.assertEqual([segment["black"] for segment in segments], [10.0, 10.0])
        self.assertEqual([segment["gray"] for segment in segments], [60.0, 60.0])
        self.assertEqual([segment["white"] for segment in segments], [90.0, 90.0])
        # 无选中分段：目标不可编辑，卡片写入不落地。
        workspace.update_page_params(
            path_page.page_id, {"path_selected_segments": []}, recompute=False
        )
        latest3 = workspace.get_page(path_page.page_id)
        target3 = provider.display_target(latest3)
        self.assertFalse(target3.editable)
        before_segments = list(latest3.provenance["params"]["path_segments"])
        state.set_levels(path_page.page_id, 1.0, 2.0, 3.0)
        self.assertEqual(
            workspace.get_page(path_page.page_id).provenance["params"]["path_segments"],
            before_segments,
        )

    # ------------------------------------------------------------------ 路径页时间绑定与定位器场景
    def test_path_provider_binds_time_and_exposes_slice_locator_scene(self):
        from bandscope.builtin.slicing.common import capture_source_volume, source_settings
        from bandscope.core.interval_binding import INTERVAL_KIND_TIME
        from bandscope.core.slice_locator_scene import SliceLocatorScene

        workspace, data, _canvas, _shell = self.boot(window=False)
        fixture, _source_id, source = self._fixture_and_source(
            name="path_time_locator.npz", frame_index=1
        )
        page, _view_id = self._make_xy_source_page(source)
        workspace.update_page_params(
            page.page_id,
            {
                "_path_draft": [
                    PathNode(0, 1, "P1").to_mapping(),
                    PathNode(3, 1, "P2").to_mapping(),
                ]
            },
            recompute=False,
        )
        receipt = self.plugin.runtime.generate_path_slice()
        self.assertIsNotNone(receipt)
        self.assertTrue(receipt.ok, receipt.message)
        path_page = workspace.get_page(receipt.page_id)
        axes = data.list_axes(path_page.source_id)
        binding = self.plugin.path_provider.interval_binding(path_page, axes, kind=INTERVAL_KIND_TIME)
        self.assertIsNotNone(binding)
        self.assertEqual(binding.kind, INTERVAL_KIND_TIME)
        self.assertEqual(binding.space.key, "delay")
        np.testing.assert_allclose(binding.space.coords, fixture["scan"])
        self.assertAlmostEqual(binding.interval.low, float(fixture["scan"][1]))
        self.assertTrue(binding.interval.locked)
        new_interval = binding.space.as_interval(
            low=float(fixture["scan"][0]), up=float(fixture["scan"][3]), locked=False
        )
        updates = binding.write(new_interval)
        self.assertEqual(updates["time_range"], [0, 3])
        self.assertIsNone(updates["frame_index"])
        written = workspace.update_page_params(path_page.page_id, updates, recompute=False)
        self.assertTrue(written.ok, written.message)
        latest = workspace.get_page(path_page.page_id)
        path_source = latest.provenance["params"]["path_source"]
        info = capture_source_volume(
            data,
            latest,
            source_settings(latest.provenance["params"]),
            source_page_id=path_source.get("source_page_id"),
        )
        expected = np.sum(fixture["data"], axis=3, dtype=np.float32)
        np.testing.assert_allclose(np.asarray(info["volume"]), expected, atol=1e-5)
        self.assertEqual(info["aggregation"], "time_interval_sum")
        self.assertIsNone(
            self.plugin.path_provider.interval_binding(latest, axes, kind="axis")
        )
        scene = self.plugin.path_provider.slice_locator_scene(latest, data)
        self.assertIsInstance(scene, SliceLocatorScene)
        self.assertEqual(scene.page_id, path_page.page_id)
        self.assertEqual(scene.axis, 2)
        self.assertEqual(scene.space.key, "E")
        self.assertEqual(
            tuple(np.asarray(scene.volume).shape),
            (int(fixture["kx"].size), int(fixture["ky"].size), int(fixture["E"].size)),
        )
        self.assertEqual(len(scene.display), 3)
        self.assertEqual(scene.display[1], "magma")
        self.assertFalse(scene.include_zero)
        self.assertTrue(scene.exact)
        np.testing.assert_allclose(scene.volume, expected, atol=1e-5)
        self.assertAlmostEqual(scene.interval.low, float(np.min(fixture["E"])))
        self.assertAlmostEqual(scene.interval.up, float(np.max(fixture["E"])))
        hash(scene.data_key)
        self.assertIsNone(self.plugin.path_provider.slice_locator_scene(latest, None))


class PathSegmentFieldPolicyTests(unittest.TestCase):
    """分段多值字段：只改被编辑字段，不抹平其他分段的独立显示参数。"""

    def make_model(self):
        return PathSliceModel(
            nodes=[PathNode(0, 1, "A"), PathNode(2, 1, "B"), PathNode(2, 3, "C")],
            segments=[
                PathSegmentStyle(gray=40, white=80, colormap_end=0.3),
                PathSegmentStyle(
                    gray=70, white=95, colormap_end=0.9, intensity_map="对数"
                ),
            ],
            selected=[0, 1],
        )

    def test_common_values_mark_differing_fields_as_multi_value(self):
        model = self.make_model()
        common = common_segment_values(model.segments, [0, 1])
        self.assertIsNone(common["gray"])
        self.assertIsNone(common["white"])
        self.assertIsNone(common["colormap_end"])
        self.assertIsNone(common["intensity_map"])
        self.assertEqual(common["colormap_start"], 0.0)
        self.assertEqual(common["thickness"], 0.0)

    def test_updating_levels_does_not_flatten_other_segment_fields(self):
        model = self.make_model()
        model.update_selected(gray=45)
        self.assertEqual([s.gray for s in model.segments], [45, 45])
        self.assertEqual([s.white for s in model.segments], [80, 95])
        self.assertEqual([s.colormap_end for s in model.segments], [0.3, 0.9])
        self.assertEqual(
            [s.intensity_map for s in model.segments], ["线性", "对数"]
        )
        model.update_selected(colormap_start=0.2)
        self.assertEqual([s.colormap_start for s in model.segments], [0.2, 0.2])
        self.assertEqual([s.colormap_end for s in model.segments], [0.3, 0.9])
        self.assertEqual([s.gray for s in model.segments], [45, 45])

    def test_round_trip_preserves_independent_segment_fields(self):
        model = self.make_model()
        params = {}
        model.write_params(params)
        restored = PathSliceModel.from_params(params)
        self.assertEqual([s.gray for s in restored.segments], [40, 70])
        self.assertEqual([s.white for s in restored.segments], [80, 95])
        self.assertEqual([s.colormap_end for s in restored.segments], [0.3, 0.9])
        self.assertEqual(
            [s.intensity_map for s in restored.segments], ["线性", "对数"]
        )


if __name__ == "__main__":
    unittest.main()
