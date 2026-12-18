# -*- coding: utf-8 -*-
"""builtin.local_enhancement 的 2.0 架构等价覆盖（离屏、合成数据）。"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
import unittest
from dataclasses import replace
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("MPLBACKEND", "Agg")

import numpy as np

from PyQt5.QtCore import QCoreApplication, QEvent
from PyQt5.QtWidgets import QApplication, QWidget

from bandscope.contracts.canvas import (
    Box3D,
    EventAction,
    Handle2D,
    Handle3D,
    Label3D,
    PointerEvent2D,
    PointerEvent3D,
    RaySegment3D,
    Rect2D,
    Text2D,
)
from bandscope.contracts.data import DataKind
from bandscope.contracts.plugin import BandScopePlugin, PluginOrigin
from bandscope.contracts.services import (
    CORE_CANVAS,
    CORE_COMPUTE,
    CORE_DATA,
    CORE_WORKSPACE,
    EXT_CANVAS_TEST_SURFACES,
    EXT_CANVAS_TOOLS,
    EXT_PAGE_TYPES,
    EXT_UI_SLOTS,
)
from bandscope.kernel.lifecycle import KernelRuntime

from tests.integration._v2_slice_support import write_synthetic_4d
from tests.builtin.test_slicing_axis import _CancelToken, ensure_app, process_events


class _Volume3DProvider:
    page_kind = "test.enh:volume3d"
    display_name = "测试三维页"
    requires_source = True
    can_duplicate = True
    surface_kind = "3d"
    export_formats = ()

    def create_initial_params(self, init_args, ctx):
        return dict(init_args.get("params") or {})

    def compute_render_model(self, page, data, cancel):
        return data.capture_view_data(page_id=page.page_id, scope="displayed_current")

    def create_view_controller(self, view_id, page, parent_widget, ctx):
        return None

    def serialize_page(self, page):
        return dict(page.provenance.get("params") or {})

    def deserialize_page(self, payload, schema_version):
        return dict(payload or {})

    def export_payload(self, page, format_id, data):
        raise RuntimeError("not used")


class _Map2DProvider(_Volume3DProvider):
    page_kind = "test.enh:map2d"
    display_name = "测试二维页"
    surface_kind = "2d"

    def compute_render_model(self, page, data, cancel):
        snapshot = data.capture_view_data(page_id=page.page_id, scope="displayed_current")
        array = np.asarray(snapshot.array)
        if array.ndim != 2:
            raise ValueError("二维测试页需要二维快照")
        return replace(
            snapshot, kind=DataKind.MAP_2D, array=np.ascontiguousarray(array.T),
            axes=tuple(snapshot.axes[:2]),
        )


class _EnhPagesPlugin(BandScopePlugin):
    def activate(self, ctx):
        ctx.contribute(EXT_PAGE_TYPES, _Volume3DProvider())
        ctx.contribute(EXT_PAGE_TYPES, _Map2DProvider())

    def deactivate(self):
        return None


def _phys_from_index(values, index):
    arr = np.asarray(values, dtype=np.float64)
    if arr.size == 1:
        return float(arr[0])
    return float(np.interp(float(index), np.arange(arr.size, dtype=np.float64), arr))


def _index_from_phys(values, physical):
    arr = np.asarray(values, dtype=np.float64)
    indices = np.arange(arr.size, dtype=np.float64)
    if arr[0] > arr[-1]:
        arr = arr[::-1]
        indices = indices[::-1]
    return float(np.interp(float(physical), arr, indices))


class LocalEnhancementTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="bandscope-enhancement-")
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

    def boot(self, *, window: bool = False):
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
        instance = runtime.active_instance("builtin.local_enhancement")
        self.assertIsNotNone(instance)
        self.plugin = instance.plugin
        self.enh_ctx = instance.context
        self.enh_runtime = self.plugin.runtime
        workspace = runtime.services.lookup(CORE_WORKSPACE)
        data = runtime.services.lookup(CORE_DATA)
        canvas = runtime.services.lookup(CORE_CANVAS)
        shell = runtime.services.lookup("core.shell")
        pages_instance = runtime.activate_plugin_object(
            _EnhPagesPlugin(),
            plugin_id="test.enh_pages",
            version="2.0.0",
            origin=PluginOrigin.LOCAL_UNSIGNED,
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

    def _load_fixture(self, *, name="enh_source.npz", shape=(4, 3, 5, 4)):
        fixture = write_synthetic_4d(self.tmp_root / name, shape=shape)
        receipt = self.data.load_source(fixture["path"], display_name="合成 4D")
        self.assertTrue(receipt.ok, receipt.message)
        return fixture, receipt.source_id

    def _make_page(self, page_kind, source_id, params, *, title="测试页", open_view=True, activate=True):
        receipt = self.workspace.create_page(
            page_kind,
            source_id=source_id,
            params=params,
            title=title,
            open_view=open_view,
            activate=activate,
        )
        self.assertTrue(receipt.ok, receipt.message)
        return self.workspace.get_page(receipt.page_id), receipt

    def _layer_items(self, view_id):
        layer = self.enh_runtime._layers.get(str(view_id))
        if layer is None:
            self.enh_runtime.sync_view(view_id)
            layer = self.enh_runtime._layers.get(str(view_id))
        self.assertIsNotNone(layer)
        return tuple(layer.items())

    # ------------------------------------------------------------------ 注册 / 卡片
    def test_slot_and_tool_registration_and_display_target_card_actions(self):
        workspace, data, canvas, _shell = self.boot(window=True)
        slot_items = [
            item for item in self.enh_ctx.contributions(EXT_UI_SLOTS)
            if getattr(item, "item_id", "") == "anchor:card.display_target"
        ]
        self.assertEqual(len(slot_items), 1)
        item = slot_items[0]
        self.assertEqual(item.slot_id, "sidebar.right.cards")
        self.assertIsNone(item.anchor)
        self.assertEqual(item.when.view_kinds, ("2d", "3d"))
        self.assertIsNone(getattr(item.widget_factory, "__self__", None))
        self.assertIsNone(getattr(item.widget_factory, "__closure__", None))
        tool_providers = [
            p for p in self.enh_ctx.contributions(EXT_CANVAS_TOOLS)
            if getattr(p, "tool_id", "") == "builtin.local_enhancement:region_edit"
        ]
        self.assertEqual(len(tool_providers), 1)
        self.assertEqual(tool_providers[0].tool.exclusivity_group, "pointer_tool")
        fixture, source_id = self._load_fixture()
        page, receipt = self._make_page(
            "test.enh:volume3d", source_id, {"frame_index": 0}, title="三维增强页"
        )
        self.assertIsNotNone(receipt.view_id)
        self.assertEqual(workspace.active_page().page_id, page.page_id)
        slot_host = self.window.slot_host("sidebar.right.cards")
        if slot_host is not None:
            self.assertIn(
                "anchor:card.display_target",
                [entry[0] for entry in slot_host.ordered_items()],
            )
        # 用贡献项里的模块级工厂创建卡片（走随附插件加载后的真实模块，而非测试侧副本）。
        card = item.widget_factory(None, self.enh_ctx)
        self.assertIsNotNone(card)
        self.assertEqual(type(card).__name__, "DisplayTargetCard")
        self.assertIn(card, self.enh_runtime._cards)
        # G4-018：1.x 卡片无头部新建/删除按钮，仅标题 + 下拉框 + 锁定按钮。
        self.assertEqual(card.title_label.text(), "显示对象")
        self.assertFalse(hasattr(card, "add_button"))
        self.assertFalse(hasattr(card, "delete_button"))
        self.assertIsNone(card.findChild(QWidget, "enhancement_add_button"))
        self.assertIsNone(card.findChild(QWidget, "enhancement_delete_button"))
        # 通过右键/内部同一个 runtime 入口新建区域 -> 下拉出现 R1，删除恢复背景与全部显示。
        created = self.enh_runtime.add_region()
        self.assertIsNotNone(created)
        state = workspace.get_page(page.page_id).provenance["params"]["local_enhancement"]
        self.assertEqual(len(state["regions"]), 1)
        region = state["regions"][0]
        self.assertEqual(region["name"], "R1")
        self.assertEqual(region["view"], "3d")
        self.assertEqual(tuple(region["axes"]), ("X", "Y", "E"))
        # 新区域占 1/3 跨度，位于域中心。
        np.testing.assert_allclose(
            region["bounds"], (1.0, 2.0, 2.0 / 3.0, 4.0 / 3.0, 4.0 / 3.0, 8.0 / 3.0), atol=1e-6
        )
        combo_texts = [card.combo.itemText(i) for i in range(card.combo.count())]
        self.assertIn("R1", combo_texts)
        self.assertEqual(card.combo.currentData(), region["region_id"])
        self.assertEqual(
            (self.enh_runtime.card_state() or {}).get("selected_id"), region["region_id"]
        )
        # 重命名（下拉框可编辑提交）同步 name/label。
        card.combo.rename_committed.emit("ROI-A")
        renamed_state = workspace.get_page(page.page_id).provenance["params"]["local_enhancement"]
        self.assertEqual(renamed_state["regions"][0]["name"], "ROI-A")
        self.assertEqual(renamed_state["regions"][0]["label"], "ROI-A")
        # 锁定范围写入区域自己的实测范围。
        card.lock_button.setChecked(True)
        locked_state = workspace.get_page(page.page_id).provenance["params"]["local_enhancement"]
        self.assertIsNotNone(locked_state["regions"][0].get("locked_range"))
        card.lock_button.setChecked(False)
        unlocked_state = workspace.get_page(page.page_id).provenance["params"]["local_enhancement"]
        self.assertIsNone(unlocked_state["regions"][0].get("locked_range"))
        # 选择「全部显示」再删除不可用；切回区域后可删除。
        card.combo.setCurrentIndex(card.combo.findData("__show_all__"))
        show_all_state = workspace.get_page(page.page_id).provenance["params"]["local_enhancement"]
        self.assertTrue(show_all_state["show_all_regions"])
        self.assertTrue((self.enh_runtime.card_state() or {}).get("show_all"))
        card.combo.setCurrentIndex(card.combo.findData(region["region_id"]))
        self.assertTrue(self.enh_runtime.delete_region(region["region_id"]))
        self.assertEqual(len(workspace.get_page(page.page_id).provenance["params"]["local_enhancement"]["regions"]), 0)
        self.assertEqual(card.combo.count(), 2)
        self.assertEqual((self.enh_runtime.card_state() or {}).get("regions"), [])
        del fixture

    def test_right_panel_card_order_matches_1x_under_order_item_id_sort(self):
        """G3-020：相机 → 显示对象 → 色阶 → 不透明度 → 去噪（按 (order, item_id) 排序）。"""
        from bandscope.contracts.services import EXT_UI_SLOTS

        workspace, _data, _canvas, _shell = self.boot()
        contributions = [
            item
            for item in self.runtime.extensions.contributions(EXT_UI_SLOTS)
            if getattr(item, "slot_id", "") == "sidebar.right.cards"
        ]
        ordered_ids = [
            item.item_id
            for item in sorted(contributions, key=lambda c: (float(c.order), str(c.item_id)))
        ]
        expected = [
            "anchor:card.camera",
            "anchor:card.display_target",
            "anchor:card.levels",
            "anchor:card.opacity",
            "anchor:card.denoise",
        ]
        present = [item_id for item_id in ordered_ids if item_id in expected]
        self.assertEqual(present, expected)
        by_id = {item.item_id: float(item.order) for item in contributions}
        self.assertLess(by_id["anchor:card.camera"], by_id["anchor:card.display_target"])
        self.assertLess(by_id["anchor:card.display_target"], by_id["anchor:card.levels"])
        self.assertLess(by_id["anchor:card.levels"], by_id["anchor:card.opacity"])
        self.assertLess(by_id["anchor:card.opacity"], by_id["anchor:card.denoise"])
        del workspace

    # ------------------------------------------------------------------ 3D Box3D 拖动/缩放与相机仲裁
    def test_3d_box3d_overlay_drag_resize_and_camera_arbitration(self):
        workspace, data, canvas, _shell = self.boot(window=True)
        fixture, source_id = self._load_fixture(name="enh_3d.npz")
        page, receipt = self._make_page(
            "test.enh:volume3d", source_id, {"frame_index": 0}, title="三维增强"
        )
        view_id = receipt.view_id
        proxy_canvas = self.enh_ctx.get_service(CORE_CANVAS)
        region = self.enh_runtime.add_region()
        self.assertIsNotNone(region)
        rid = region["region_id"]
        # 1.x 对齐：添加区域后立即激活交互盒编辑工具并发出 7 个 3D 手柄（无需二次激活）。
        self.assertIs(canvas.active_tool(view_id), self.enh_runtime.tool)
        self.assertTrue(proxy_canvas.activate_tool(view_id, "builtin.local_enhancement:region_edit"))
        self.assertIs(canvas.active_tool(view_id), self.enh_runtime.tool)
        items = self._layer_items(view_id)
        boxes = [i for i in items if isinstance(i, Box3D)]
        self.assertEqual(len(boxes), 1)
        box = boxes[0]
        self.assertEqual(box.hit_id, f"region:{rid}")
        self.assertFalse(box.style.dim_volume)
        e_a = _phys_from_index(fixture["E"], 4.0 / 3.0)
        e_b = _phys_from_index(fixture["E"], 8.0 / 3.0)
        np.testing.assert_allclose(
            box.bounds_data,
            ((-0.4, 0.4), (-2.0 / 3.0, 2.0 / 3.0), (min(e_a, e_b), max(e_a, e_b))),
            atol=1e-6,
        )
        handles = [i for i in items if isinstance(i, Handle3D)]
        self.assertEqual(len(handles), 7)
        self.assertEqual(
            {h.hit_id.split(":")[-1] for h in handles},
            {"x0", "x1", "y0", "y1", "e0", "e1", "c"},
        )
        self.assertTrue(all(h.hit_id.startswith(f"handle3d:{rid}:") for h in handles))
        self.assertTrue(all(h.radius_px >= 12.0 for h in handles))
        # 3D 视图不绘制区域标记：只有盒框与手柄。
        self.assertFalse(any(isinstance(i, Label3D) for i in items))
        tool = self.enh_runtime.tool
        # 拖动：垂直射线穿过盒中心；移动射线 +0.1/+0.05 世界坐标 → 数据坐标平移。
        center_data = (0.0, 0.0, 0.0)
        center_world = proxy_canvas.map_3d_data_to_world(view_id, center_data)
        self.assertIsNotNone(center_world)
        press_ray = RaySegment3D(
            origin_world=(center_world[0], center_world[1], -5.0),
            direction_world=(0.0, 0.0, 1.0),
        )
        press = PointerEvent3D(
            view_id=view_id, page_id=page.page_id, phase="press", button="left",
            modifiers=frozenset(), viewport_xy=(0.0, 0.0), ray=press_ray,
            hit_overlay_id=f"region:{rid}", display_scope="single_frame", frame_index=0,
        )
        self.assertIs(tool.on_pointer_event(press), EventAction.CONSUME)
        moved_world = (center_world[0] + 0.1, center_world[1] + 0.05, center_world[2])
        move_ray = RaySegment3D(
            origin_world=(moved_world[0], moved_world[1], -5.0),
            direction_world=(0.0, 0.0, 1.0),
        )
        move = PointerEvent3D(
            view_id=view_id, page_id=page.page_id, phase="move", button="left",
            modifiers=frozenset(), viewport_xy=(0.0, 0.0), ray=move_ray,
            display_scope="single_frame", frame_index=0,
        )
        self.assertIs(tool.on_pointer_event(move), EventAction.CONSUME)
        moved_data = proxy_canvas.map_3d_world_to_data(view_id, moved_world)
        self.assertIsNotNone(moved_data)
        delta = tuple(float(moved_data[i]) - float(center_data[i]) for i in range(3))
        new_center = tuple(float(center_data[i]) + delta[i] for i in range(3))
        kx = np.asarray(fixture["kx"]); ky = np.asarray(fixture["ky"]); ez = np.asarray(fixture["E"])
        old_physical = (-0.4, 0.4, -2.0 / 3.0, 2.0 / 3.0, min(e_a, e_b), max(e_a, e_b))
        expected_physical = tuple(v + delta[i // 2] for i, v in enumerate(old_physical))
        def _pair(values, low_phys, high_phys):
            return tuple(sorted((_index_from_phys(values, low_phys), _index_from_phys(values, high_phys))))
        expected_bounds = (
            *_pair(kx, expected_physical[0], expected_physical[1]),
            *_pair(ky, expected_physical[2], expected_physical[3]),
            *_pair(ez, expected_physical[4], expected_physical[5]),
        )
        state = workspace.get_page(page.page_id).provenance["params"]["local_enhancement"]
        region_obj = state["regions"][0]
        np.testing.assert_allclose(region_obj["bounds"], expected_bounds, atol=1e-5)
        release = PointerEvent3D(
            view_id=view_id, page_id=page.page_id, phase="release", button="left",
            modifiers=frozenset(), viewport_xy=(0.0, 0.0), ray=move_ray,
            display_scope="single_frame", frame_index=0,
        )
        self.assertIs(tool.on_pointer_event(release), EventAction.CONSUME)
        topics = [topic for topic, _payload in self.enh_runtime._published] if hasattr(self.enh_runtime, "_published") else []
        # 释放后叠加层 Box3D 跟随新边界。
        items_after = self._layer_items(view_id)
        box_after = next(i for i in items_after if isinstance(i, Box3D))
        box_physical = (
            box_after.bounds_data[0][0], box_after.bounds_data[0][1],
            box_after.bounds_data[1][0], box_after.bounds_data[1][1],
            box_after.bounds_data[2][0], box_after.bounds_data[2][1],
        )
        np.testing.assert_allclose(box_physical, expected_physical, atol=1e-5)
        # 1.x 六面手柄缩放：拖动 x1 面中心沿 X 轴扩展。
        x1_before = box_after.bounds_data[0][1]
        face_press_world = proxy_canvas.map_3d_data_to_world(
            view_id,
            (
                x1_before,
                (box_after.bounds_data[1][0] + box_after.bounds_data[1][1]) / 2.0,
                (box_after.bounds_data[2][0] + box_after.bounds_data[2][1]) / 2.0,
            ),
        )
        face_press_ray = RaySegment3D(
            origin_world=(face_press_world[0], face_press_world[1], -5.0),
            direction_world=(0.0, 0.0, 1.0),
        )
        face_move_ray = RaySegment3D(
            origin_world=(face_press_world[0] + 0.05, face_press_world[1], -5.0),
            direction_world=(0.0, 0.0, 1.0),
        )
        self.assertIs(
            tool.on_pointer_event(
                PointerEvent3D(
                    view_id=view_id, page_id=page.page_id, phase="press", button="left",
                    modifiers=frozenset(), viewport_xy=(0.0, 0.0), ray=face_press_ray,
                    hit_overlay_id=f"handle3d:{rid}:x1", hit_handle_id=f"handle3d:{rid}:x1",
                    display_scope="single_frame", frame_index=0,
                )
            ),
            EventAction.CONSUME,
        )
        self.assertIs(
            tool.on_pointer_event(
                PointerEvent3D(
                    view_id=view_id, page_id=page.page_id, phase="move", button="left",
                    modifiers=frozenset(), viewport_xy=(10.0, 0.0), ray=face_move_ray,
                    display_scope="single_frame", frame_index=0,
                )
            ),
            EventAction.CONSUME,
        )
        self.assertIs(
            tool.on_pointer_event(
                PointerEvent3D(
                    view_id=view_id, page_id=page.page_id, phase="release", button="left",
                    modifiers=frozenset(), viewport_xy=(10.0, 0.0), ray=face_move_ray,
                    display_scope="single_frame", frame_index=0,
                )
            ),
            EventAction.CONSUME,
        )
        box_after_face = next(i for i in self._layer_items(view_id) if isinstance(i, Box3D))
        self.assertGreater(box_after_face.bounds_data[0][1], x1_before)
        np.testing.assert_allclose(box_after_face.bounds_data[1], box_after.bounds_data[1], atol=1e-5)
        np.testing.assert_allclose(box_after_face.bounds_data[2], box_after.bounds_data[2], atol=1e-5)
        box_after = box_after_face
        # 缩放手柄：兼容旧 3-bit 角点手柄 111。
        corner_before = (box_after.bounds_data[0][1], box_after.bounds_data[1][1], box_after.bounds_data[2][1])
        resize_press = PointerEvent3D(
            view_id=view_id, page_id=page.page_id, phase="press", button="left",
            modifiers=frozenset(), viewport_xy=(0.0, 0.0), ray=press_ray,
            hit_overlay_id=f"region:{rid}", hit_handle_id=f"handle3d:{rid}:111",
            display_scope="single_frame", frame_index=0,
        )
        self.assertIs(tool.on_pointer_event(resize_press), EventAction.CONSUME)
        self.assertIs(tool.on_pointer_event(move), EventAction.CONSUME)
        self.assertIs(tool.on_pointer_event(release), EventAction.CONSUME)
        items_resized = self._layer_items(view_id)
        box_resized = next(i for i in items_resized if isinstance(i, Box3D))
        expected_high = tuple(corner_before[i] + delta[i] for i in range(3))
        expected_box = (
            (box_after.bounds_data[0][0], expected_high[0]),
            (box_after.bounds_data[1][0], expected_high[1]),
            (box_after.bounds_data[2][0], expected_high[2]),
        )
        for axis in range(3):
            np.testing.assert_allclose(box_resized.bounds_data[axis], expected_box[axis], atol=1e-5)
        # 相机仲裁（离屏 3D 测试面）：命中盒面返回 CONSUME 锁相机，空白射线放行。
        surface = None
        for provider in self.enh_ctx.contributions(EXT_CANVAS_TEST_SURFACES):
            if getattr(provider, "surface_kind", "") == "3d":
                surface = provider.create(view_id=view_id)
                break
        self.assertIsNotNone(surface)
        self._surfaces.append(surface)
        snapshot = self.data.capture_view_data(page_id=page.page_id, scope="displayed_current")
        surface.set_volume(snapshot)
        surface.set_active_tool(tool)
        ray = surface.pick_ray((400.0, 300.0))
        hit_press = PointerEvent3D(
            view_id=view_id, page_id=page.page_id, phase="press", button="left",
            modifiers=frozenset(), viewport_xy=(400.0, 300.0), ray=ray,
            hit_overlay_id=f"region:{rid}", display_scope="single_frame", frame_index=0,
        )
        self.assertIs(surface.dispatch_pointer(hit_press), EventAction.CONSUME)
        self.assertTrue(surface.camera_locked)
        hit_release = PointerEvent3D(
            view_id=view_id, page_id=page.page_id, phase="release", button="left",
            modifiers=frozenset(), viewport_xy=(400.0, 300.0), ray=ray,
            display_scope="single_frame", frame_index=0,
        )
        surface.dispatch_pointer(hit_release)
        self.assertFalse(surface.camera_locked)
        miss_ray = surface.pick_ray((1.0, 1.0))
        miss_press = PointerEvent3D(
            view_id=view_id, page_id=page.page_id, phase="press", button="left",
            modifiers=frozenset(), viewport_xy=(1.0, 1.0), ray=miss_ray,
            display_scope="single_frame", frame_index=0,
        )
        self.assertIs(surface.dispatch_pointer(miss_press), EventAction.PASS_THROUGH)
        self.assertFalse(surface.camera_locked)
        del topics

    # ------------------------------------------------------------------ 2D 矩形拖动/缩放与旋转共存
    def test_2d_rect2d_overlay_drag_resize_and_rotation_coexistence(self):
        workspace, data, canvas, _shell = self.boot(window=True)
        fixture, source_id = self._load_fixture(name="enh_2d.npz")
        page, receipt = self._make_page(
            "test.enh:map2d",
            source_id,
            {"slice_info": {"axis": 2, "index": 0}},
            title="二维增强",
        )
        view_id = receipt.view_id
        self.assertIsNotNone(view_id)
        proxy_canvas = self.enh_ctx.get_service(CORE_CANVAS)
        region = self.enh_runtime.add_region()
        self.assertIsNotNone(region)
        rid = region["region_id"]
        # 1.x 对齐：2D 新增区域同样自动激活编辑工具并给出 9 个手柄（四角、四边中点、中心）。
        self.assertIs(canvas.active_tool(view_id), self.enh_runtime.tool)
        self.assertTrue(proxy_canvas.activate_tool(view_id, "builtin.local_enhancement:region_edit"))
        items = self._layer_items(view_id)
        rects = [i for i in items if isinstance(i, Rect2D)]
        self.assertEqual(len(rects), 1)
        rect = rects[0]
        self.assertEqual(rect.id, f"region:{rid}")
        np.testing.assert_allclose((rect.x0, rect.x1, rect.y0, rect.y1), (-0.4, 0.4, -2.0 / 3.0, 2.0 / 3.0), atol=1e-6)
        handles_2d = [i for i in items if isinstance(i, Handle2D)]
        self.assertEqual(len(handles_2d), 9)
        self.assertEqual(
            {h.hit_id.split(":")[-1] for h in handles_2d},
            {"x0y0", "x1y0", "x1y1", "x0y1", "x0", "x1", "y0", "y1", "c"},
        )
        self.assertTrue(any(isinstance(i, Text2D) for i in items))
        state = workspace.get_page(page.page_id).provenance["params"]["local_enhancement"]
        bounds_before = tuple(state["regions"][0]["bounds"])
        tool = self.enh_runtime.tool
        press = PointerEvent2D(
            view_id=view_id, page_id=page.page_id, phase="press", button="left",
            modifiers=frozenset(), viewport_xy=(0.0, 0.0), data_xy=(0.0, 0.0),
            in_axes=True, pixel_tolerance_data=(0.01, 0.01),
        )
        self.assertIs(tool.on_pointer_event(press), EventAction.CONSUME)
        move = PointerEvent2D(
            view_id=view_id, page_id=page.page_id, phase="move", button="left",
            modifiers=frozenset(), viewport_xy=(0.0, 0.0), data_xy=(0.4, 1.0),
            in_axes=True, pixel_tolerance_data=(0.01, 0.01),
        )
        self.assertIs(tool.on_pointer_event(move), EventAction.CONSUME)
        release = replace(move, phase="release")
        self.assertIs(tool.on_pointer_event(release), EventAction.CONSUME)
        moved_state = workspace.get_page(page.page_id).provenance["params"]["local_enhancement"]
        moved_bounds = tuple(moved_state["regions"][0]["bounds"])
        np.testing.assert_allclose(
            moved_bounds,
            (1.5, 2.5, 0.6666667 + 0.5, 1.3333333 + 0.5),
            atol=1e-5,
        )
        self.assertEqual(moved_state["revision"], 2)
        items_moved = self._layer_items(view_id)
        rect_moved = next(i for i in items_moved if isinstance(i, Rect2D))
        # 逻辑 1.5..2.5 / 1.1667..1.8333 -> 物理坐标。
        kx_coords = np.asarray(fixture["kx"])
        ky_coords = np.asarray(fixture["ky"])
        np.testing.assert_allclose(
            (rect_moved.x0, rect_moved.x1, rect_moved.y0, rect_moved.y1),
            (
                _phys_from_index(kx_coords, moved_bounds[0]),
                _phys_from_index(kx_coords, moved_bounds[1]),
                _phys_from_index(ky_coords, moved_bounds[2]),
                _phys_from_index(ky_coords, moved_bounds[3]),
            ),
            atol=1e-5,
        )
        # 用右上角手柄缩放。
        kx_coords_2 = np.asarray(fixture["kx"])
        corner_physical = (rect_moved.x1, rect_moved.y1)
        resize_press = replace(press, hit_handle_id=f"handle:{rid}:x1y1", data_xy=corner_physical)
        self.assertIs(tool.on_pointer_event(resize_press), EventAction.CONSUME)
        resize_move = replace(move, data_xy=(0.8, 1.0))
        self.assertIs(tool.on_pointer_event(resize_move), EventAction.CONSUME)
        self.assertIs(tool.on_pointer_event(replace(resize_move, phase="release")), EventAction.CONSUME)
        resized_state = workspace.get_page(page.page_id).provenance["params"]["local_enhancement"]
        resized_bounds = tuple(resized_state["regions"][0]["bounds"])
        np.testing.assert_allclose(
            resized_bounds,
            (1.5, 2.0 + (0.8 - 0.4) / 1.2, 0.6666667 + 0.5, 1.5),
            atol=1e-5,
        )
        # 旋转 / E 翻转共存：显示属性变化不改区域逻辑坐标，叠加层几何不变。
        params = workspace.get_page(page.page_id).provenance["params"]
        params["rotation_deg"] = 30.0
        params["e_flipped"] = True
        self.enh_runtime.sync_view(view_id)
        state_after_rotation = workspace.get_page(page.page_id).provenance["params"]["local_enhancement"]
        self.assertEqual(tuple(state_after_rotation["regions"][0]["bounds"]), resized_bounds)
        items_rotated = self._layer_items(view_id)
        rect_rotated = next(i for i in items_rotated if isinstance(i, Rect2D))
        np.testing.assert_allclose(
            (rect_rotated.x0, rect_rotated.x1, rect_rotated.y0, rect_rotated.y1),
            (
                _phys_from_index(kx_coords, resized_bounds[0]),
                _phys_from_index(kx_coords, resized_bounds[1]),
                _phys_from_index(ky_coords, resized_bounds[2]),
                _phys_from_index(ky_coords, resized_bounds[3]),
            ),
            atol=1e-5,
        )
        # 旋转/翻转后的真实 2D 画布：落点与拖拽仍作用于同一数据坐标。
        snapshot = self.data.capture_view_data(page_id=page.page_id, scope="displayed_current")
        from dataclasses import replace as dc_replace
        surface = None
        for provider in self.enh_ctx.contributions(EXT_CANVAS_TEST_SURFACES):
            if getattr(provider, "surface_kind", "") == "2d":
                surface = provider.create(view_id=view_id)
                break
        self.assertIsNotNone(surface)
        self._surfaces.append(surface)
        surface_snapshot = dc_replace(
            snapshot, kind=DataKind.MAP_2D, array=np.ascontiguousarray(np.asarray(snapshot.array).T),
            axes=tuple(snapshot.axes[:2]),
        )
        surface.set_map(surface_snapshot, e_flipped=True, z_rotated=True)
        surface.set_active_tool(tool)
        inside_physical = (0.2, 0.4)
        vp = surface.map_data_to_viewport(*inside_physical)
        self.assertIsNotNone(vp)
        drag_press = PointerEvent2D(
            view_id=view_id, page_id=page.page_id, phase="press", button="left",
            modifiers=frozenset(), viewport_xy=vp, data_xy=None, in_axes=True,
            pixel_tolerance_data=(0.0, 0.0),
        )
        self.assertIs(surface.dispatch_pointer(drag_press), EventAction.CONSUME)
        self.assertTrue(surface.camera_locked)
        outside_vp = surface.map_data_to_viewport(-1.5, -1.8)
        outside_press = PointerEvent2D(
            view_id=view_id, page_id=page.page_id, phase="press", button="left",
            modifiers=frozenset(), viewport_xy=outside_vp, data_xy=None, in_axes=True,
            pixel_tolerance_data=(0.0, 0.0),
        )
        surface.dispatch_pointer(PointerEvent2D(
            view_id=view_id, page_id=page.page_id, phase="release", button="left",
            modifiers=frozenset(), viewport_xy=vp, data_xy=None, in_axes=True,
            pixel_tolerance_data=(0.0, 0.0),
        ))
        self.assertFalse(surface.camera_locked)
        self.assertIs(surface.dispatch_pointer(outside_press), EventAction.PASS_THROUGH)
        self.assertFalse(surface.camera_locked)
        del fixture

    # ------------------------------------------------------------------ 背景归一化排除区域与异步统计缓存
    def test_background_normalization_excludes_regions_and_async_stats_cache(self):
        workspace, data, _canvas, _shell = self.boot(window=False)
        fixture, source_id = self._load_fixture(name="enh_stats.npz")
        page, _receipt = self._make_page(
            "test.enh:map2d",
            source_id,
            {"slice_info": {"axis": 2, "index": 0}},
            title="统计页",
            open_view=False,
            activate=False,
        )
        info = self.enh_runtime.editing_context(page_id=page.page_id, create=True)
        self.assertIsNotNone(info)
        context = info["context"]
        state = info["state"]
        from bandscope.builtin.local_enhancement.state import (
            add_region,
            enhancement_arrays,
        )
        region = add_region(state, context)
        region["bounds"] = (2.0, 3.0, 0.0, 2.0)
        persisted = workspace.update_page_params(
            page.page_id, {"local_enhancement": state}, recompute=False
        )
        self.assertTrue(persisted.ok, persisted.message)
        ids = state["regions"]
        self.assertEqual(len(ids), 1)
        source, owned, outside = enhancement_arrays(context, state)
        self.assertEqual(source.shape, (4, 3))
        self.assertEqual(len(owned), 1)
        self.assertEqual(outside.size, 6, "区域覆盖 X=2..3 共 6 个样本")
        # 数据来源：frame 0 / E index 0 的 XY 切片（base 值）。
        expected_frame = fixture["data"][..., 0][:, :, 0]
        np.testing.assert_allclose(source, expected_frame, atol=1e-6)
        described = self.enh_runtime.describe(page)
        self.assertEqual(described["owned_sample_count"], 6)
        self.assertEqual(described["outside_sample_count"], 6)
        # 背景归一化只看区域外样本：min=1.0 (x0,y0)，max=3.5 (x1,y2)；全图 max=6.5 被排除。
        np.testing.assert_allclose(described["background_range"], (1.0, 3.5), atol=1e-5)
        self.assertAlmostEqual(float(np.max(source)), 6.5, places=5)
        np.testing.assert_allclose(
            described["regions"][0]["data_range"], (4.0, 6.5), atol=1e-5
        )
        fields = self.enh_runtime.display_fields(page)
        self.assertIsNotNone(fields)
        np.testing.assert_allclose(fields["background_range"], (1.0, 3.5), atol=1e-5)
        self.assertEqual(fields["color"].shape, source.shape)
        self.assertEqual(fields["alpha"].shape, source.shape)
        self.assertFalse(fields["background_range_from_cache"])
        # 异步统计：真实计算服务后台计算背景范围，完成后进入缓存。
        self.assertIsNotNone(self.enh_runtime.compute)
        page_id = page.page_id
        self.enh_runtime.stats.invalidate(page_id)
        hit, value, key = self.enh_runtime.request_background_stats(page)
        self.assertFalse(hit)
        self.assertIsNone(value)
        deadline = time.time() + 10.0
        while time.time() < deadline:
            hit, value = self.enh_runtime.stats.peek(page_id, key)
            if hit:
                break
            time.sleep(0.02)
        self.assertTrue(hit, "异步背景统计应完成并进入缓存")
        np.testing.assert_allclose(value, (1.0, 3.5), atol=1e-5)
        hit_again, value_again, key_again = self.enh_runtime.request_background_stats(page)
        self.assertTrue(hit_again)
        self.assertEqual(key_again, key)
        np.testing.assert_allclose(value_again, (1.0, 3.5), atol=1e-5)
        fields_cached = self.enh_runtime.display_fields(page)
        self.assertTrue(fields_cached["background_range_from_cache"])
        # 迟到结果丢弃：任务进行中区域失效 → 完成后不写缓存、不覆盖背景。
        started = threading.Event()
        gate = threading.Event()

        def slow_runner(inputs, params, cancel, progress):
            started.set()
            gate.wait(5.0)
            return (0.0, 1.0)

        self.enh_runtime.stats.invalidate(page_id)
        hit_stale, value_stale, key_stale = self.enh_runtime.request_background_stats(page, runner=slow_runner)
        self.assertFalse(hit_stale)
        self.assertTrue(started.wait(5.0), "慢统计任务应已开始")
        # 模拟区域被拖动：代次失效。
        self.enh_runtime.stats.invalidate(page_id)
        gate.set()
        deadline = time.time() + 10.0
        while time.time() < deadline and self.enh_runtime.stats.pending_count() > 0:
            time.sleep(0.02)
        self.assertEqual(self.enh_runtime.stats.pending_count(), 0)
        hit_after_stale, value_after_stale = self.enh_runtime.stats.peek(page_id, key_stale)
        self.assertFalse(hit_after_stale, "失效后的迟到统计不得写入缓存")
        self.assertIsNone(value_after_stale)
        # 失效后新提交的结果可以正常写入。
        gate2 = threading.Event()
        started2 = threading.Event()

        def second_runner(inputs, params, cancel, progress):
            started2.set()
            gate2.wait(5.0)
            return (2.0, 3.0)

        hit2, value2, key2 = self.enh_runtime.request_background_stats(page, runner=second_runner)
        self.assertFalse(hit2)
        self.assertTrue(started2.wait(5.0))
        gate2.set()
        deadline = time.time() + 10.0
        while time.time() < deadline:
            hit2, value2 = self.enh_runtime.stats.peek(page_id, key2)
            if hit2:
                break
            time.sleep(0.02)
        self.assertTrue(hit2)
        np.testing.assert_allclose(value2, (2.0, 3.0), atol=1e-9)
        del workspace, ids

    # ------------------------------------------------------------------ 停用零残留
    def test_add_region_persists_params_without_marking_custom_title(self):
        workspace, data, _canvas, _shell = self.boot(window=False)
        _fixture, source_id = self._load_fixture(name="enh_title.npz")
        receipt = workspace.create_page(
            "test.enh:volume3d",
            source_id=source_id,
            params={"frame_index": 0},
            title="",
            open_view=True,
            activate=True,
        )
        self.assertTrue(receipt.ok, receipt.message)
        before = workspace.get_page(receipt.page_id)
        self.assertFalse(before.is_custom_title)
        region = self.enh_runtime.add_region()
        self.assertIsNotNone(region)
        after = workspace.get_page(receipt.page_id)
        self.assertEqual(after.title, before.title)
        self.assertEqual(after.is_custom_title, before.is_custom_title)
        self.assertEqual(
            len(after.provenance["params"]["local_enhancement"]["regions"]), 1
        )

    def test_deactivation_clears_overlays_tool_and_card(self):
        workspace, data, canvas, _shell = self.boot(window=True)
        fixture, source_id = self._load_fixture(name="enh_deactivate.npz")
        page, receipt = self._make_page(
            "test.enh:volume3d", source_id, {"frame_index": 0}, title="待停用页"
        )
        view_id = receipt.view_id
        proxy_canvas = self.enh_ctx.get_service(CORE_CANVAS)
        self.enh_runtime.add_region()
        self.assertTrue(proxy_canvas.activate_tool(view_id, "builtin.local_enhancement:region_edit"))
        items = self._layer_items(view_id)
        self.assertTrue(any(isinstance(i, Box3D) for i in items))
        runtime = self.runtime
        ok = runtime.deactivate_plugin("builtin.local_enhancement")
        self.assertTrue(ok)
        process_events(self.app, rounds=3)
        self.assertIsNone(runtime.active_instance("builtin.local_enhancement"))
        self.assertIsNone(canvas.active_tool(view_id), "停用应经画布释放活动工具")
        self.assertTrue(self.enh_runtime.stats.closed)
        self.assertEqual(self.enh_runtime._layers, {})
        self.assertEqual(self.enh_runtime._cards, [])
        # 页面记录与已提交的增强状态保留（缺插件占位由后续波次处理），页面树仍可读到。
        kept = workspace.get_page(page.page_id)
        self.assertIsNotNone(kept)
        self.assertEqual(len(kept.provenance["params"]["local_enhancement"]["regions"]), 1)
        # 停用后插件实例的运行时引用已清空。
        self.assertIsNone(self.plugin.runtime)
        del data, fixture

    def test_add_region_opens_popup_with_coords_rename_remove_escape_and_preemption(self):
        from bandscope.contracts.services import EXT_UI_SLOTS

        workspace, _data, canvas, _shell = self.boot(window=True)
        _fixture, source_id = self._load_fixture(name="enh_popup.npz")
        page, receipt = self._make_page(
            "test.enh:volume3d", source_id, {"frame_index": 0}, title="浮窗验证"
        )
        view_id = receipt.view_id
        card_item = next(
            item for item in self.enh_ctx.contributions(EXT_UI_SLOTS)
            if item.item_id == "anchor:card.display_target"
        )
        card = card_item.widget_factory(None, self.enh_ctx)
        self.addCleanup(card.deleteLater)

        # 1. 添加区域即自动激活编辑工具、弹出坐标/改名/移除浮窗。
        region = self.enh_runtime.add_region()
        self.assertIsNotNone(region)
        rid = region["region_id"]
        self.assertIs(canvas.active_tool(view_id), self.enh_runtime.tool)
        popup = self.enh_runtime.popup
        self.assertIsNotNone(popup)
        self.assertTrue(popup.isVisible())
        self.assertEqual(popup.remove_button.text(), "移除选区")
        self.assertTrue(popup.remove_button.isEnabled())
        self.assertIn("R1", popup.title_label.text())
        self.assertEqual(popup.name_edit.placeholderText(), "R1")

        # 2. 在浮窗中实时改名，下拉框/标题/叠加层同步；清空后恢复默认 R1。
        popup.name_edit.setText("Gamma")
        popup.name_edit.textEdited.emit("Gamma")
        state = workspace.get_page(page.page_id).provenance["params"]["local_enhancement"]
        self.assertEqual(state["regions"][0]["name"], "Gamma")
        self.assertEqual(state["regions"][0]["label"], "Gamma")
        self.assertIn("Gamma", popup.title_label.text())
        self.assertIn("Gamma", card.combo.currentText())
        popup.name_edit.setText("")
        popup.name_edit.textEdited.emit("")
        state = workspace.get_page(page.page_id).provenance["params"]["local_enhancement"]
        self.assertEqual(state["regions"][0]["name"], "R1")
        self.assertIn("R1", popup.title_label.text())

        # 3. 浮窗坐标输入生效，且非法上下限被拦截报错。
        popup.edits[0].setText("0.5")
        popup.edits[1].setText("0.1")
        popup.edits[1].editingFinished.emit()
        self.assertTrue(popup.error_label.isVisible())
        popup.edits[0].setText("-0.6")
        popup.edits[1].setText("0.6")
        popup.edits[1].editingFinished.emit()
        self.assertFalse(popup.error_label.isVisible())
        box = next(i for i in self._layer_items(view_id) if isinstance(i, Box3D))
        np.testing.assert_allclose(box.bounds_data[0], (-0.6, 0.6), atol=1e-4)

        # 4. 两级 Esc：第一次先收浮窗并保留选中与工具；轻点盒框再次呼出浮窗；第二次 Esc 回到背景。
        self.assertTrue(canvas._handle_escape(view_id))
        self.assertFalse(popup.isVisible())
        self.assertIs(canvas.active_tool(view_id), self.enh_runtime.tool)
        center_world = canvas.map_3d_data_to_world(view_id, (0.0, 0.0, 0.0))
        tap_ray = RaySegment3D(
            origin_world=(center_world[0], center_world[1], -5.0),
            direction_world=(0.0, 0.0, 1.0),
        )
        tap_press = PointerEvent3D(
            view_id=view_id, page_id=page.page_id, phase="press", button="left",
            modifiers=frozenset(), viewport_xy=(200.0, 200.0), ray=tap_ray,
            hit_overlay_id=f"region:{rid}", display_scope="single_frame", frame_index=0,
        )
        tap_release = replace(tap_press, phase="release", viewport_xy=(201.0, 201.0))
        self.assertIs(self.enh_runtime.tool.on_pointer_event(tap_press), EventAction.CONSUME)
        self.assertIs(self.enh_runtime.tool.on_pointer_event(tap_release), EventAction.CONSUME)
        self.assertTrue(popup.isVisible())
        self.assertTrue(canvas._handle_escape(view_id))
        self.assertFalse(popup.isVisible())
        self.assertTrue(canvas._handle_escape(view_id))
        state = workspace.get_page(page.page_id).provenance["params"]["local_enhancement"]
        self.assertIsNone(state["selected_id"])
        self.assertIsNone(canvas.active_tool(view_id))

        # 5. 重新选中区域后，模拟其他工具抢占并退出：增强叠加层先隐藏再自动恢复。
        self.assertTrue(self.enh_runtime.select_target(rid))
        self.assertIs(canvas.active_tool(view_id), self.enh_runtime.tool)
        self.assertTrue(any(isinstance(i, Box3D) for i in self._layer_items(view_id)))
        canvas.deactivate_tool(view_id, reason="preempted")
        self.enh_runtime._on_canvas_tool_changed(
            {"view_id": view_id, "tool_id": "builtin.crop_selection:crop", "active": True}
        )
        self.assertEqual(list(self._layer_items(view_id)), [])
        self.enh_runtime._on_canvas_tool_changed(
            {"view_id": view_id, "tool_id": "builtin.crop_selection:crop", "active": False}
        )
        self.assertIs(canvas.active_tool(view_id), self.enh_runtime.tool)
        self.assertTrue(any(isinstance(i, Box3D) for i in self._layer_items(view_id)))

        # 6. 点击浮窗「移除选区」删除区域并收起浮窗、停用编辑工具。
        self.assertTrue(self.enh_runtime.show_popup_for_view(view_id))
        self.assertTrue(popup.isVisible())
        popup.remove_button.click()
        state = workspace.get_page(page.page_id).provenance["params"]["local_enhancement"]
        self.assertEqual(state["regions"], [])
        self.assertFalse(popup.isVisible())
        self.assertIsNone(canvas.active_tool(view_id))


if __name__ == "__main__":
    unittest.main()
