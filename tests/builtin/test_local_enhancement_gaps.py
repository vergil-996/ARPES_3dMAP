# -*- coding: utf-8 -*-
"""R15B 局部增强缺口补齐：继承、右键命中/删除、色带复制粘贴、显示控件联动。"""
from __future__ import annotations

import copy
import json
import os
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("MPLBACKEND", "Agg")

import numpy as np

from PyQt5.QtCore import QCoreApplication
from PyQt5.QtWidgets import QApplication

from bandscope.contracts.data import DataKind
from bandscope.contracts.plugin import BandScopePlugin, PluginOrigin
from bandscope.contracts.services import (
    CORE_CANVAS,
    CORE_DATA,
    CORE_WORKSPACE,
    EXT_PAGE_TYPES,
    EXT_UI_SLOTS,
)
from bandscope.core.display_style import new_display_style
from bandscope.core.local_enhancement import physical_bounds
from bandscope.kernel.lifecycle import KernelRuntime
from tests.builtin.test_canvas_helpers import ensure_app
from tests.integration._v2_slice_support import write_synthetic_4d


def process_events(app, rounds=2):
    for _ in range(rounds):
        app.processEvents()


class _Volume3DProvider:
    page_kind = "test.gap:volume3d"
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
    page_kind = "test.gap:map2d"
    display_name = "测试二维页"
    surface_kind = "2d"

    def compute_render_model(self, page, data, cancel):
        snapshot = data.capture_view_data(page_id=page.page_id, scope="displayed_current")
        array = np.asarray(snapshot.array)
        if array.ndim != 2:
            raise ValueError("二维测试页需要二维快照")
        return replace(
            snapshot,
            kind=DataKind.MAP_2D,
            array=np.ascontiguousarray(array.T),
            axes=tuple(snapshot.axes[:2]),
            metadata={**(snapshot.metadata or {}), "image_order": "yx"},
        )


class _Curve1DProvider(_Volume3DProvider):
    page_kind = "test.gap:curve1d"
    display_name = "测试一维页"
    surface_kind = "1d"

    def compute_render_model(self, page, data, cancel):
        raise RuntimeError("not used")


class _CustomWidgetProvider(_Volume3DProvider):
    page_kind = "test.gap:custom"
    display_name = "测试自定义页"
    surface_kind = "custom_widget"


class _GapPagesPlugin(BandScopePlugin):
    def activate(self, ctx):
        for provider in (
            _Volume3DProvider(),
            _Map2DProvider(),
            _Curve1DProvider(),
            _CustomWidgetProvider(),
        ):
            ctx.contribute(EXT_PAGE_TYPES, provider)

    def deactivate(self):
        return None


class LocalEnhancementGapTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="bandscope-enh-gap-")
        self.tmp_root = Path(self._tmp.name)
        self.runtime = None

    def tearDown(self):
        if self.runtime is not None:
            try:
                self.runtime.shutdown()
            except Exception:
                pass
            self.runtime = None
        process_events(self.app, rounds=3)
        self._tmp.cleanup()

    def boot(self):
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
        self.enh_ctx = instance.context
        self.enh_runtime = instance.plugin.runtime
        self.workspace = runtime.services.lookup(CORE_WORKSPACE)
        self.data = runtime.services.lookup(CORE_DATA)
        self.canvas = runtime.services.lookup(CORE_CANVAS)
        pages_instance = runtime.activate_plugin_object(
            _GapPagesPlugin(),
            plugin_id="test.gap_pages",
            version="2.0.0",
            origin=PluginOrigin.LOCAL_UNSIGNED,
        )
        self.assertTrue(pages_instance.active)
        fixture = write_synthetic_4d(self.tmp_root / "gap_source.npz", shape=(4, 3, 5, 4))
        load = self.data.load_source(fixture["path"], display_name="合成 4D")
        self.assertTrue(load.ok, load.message)
        self.source_id = load.source_id
        self.fixture = fixture
        return self.workspace, self.data, self.canvas

    def _make_page(
        self,
        page_kind,
        params,
        *,
        title="测试页",
        open_view=True,
        activate=True,
        parent_page_id=None,
    ):
        receipt = self.workspace.create_page(
            page_kind,
            source_id=self.source_id,
            parent_page_id=parent_page_id,
            params=params,
            title=title,
            open_view=open_view,
            activate=activate,
        )
        self.assertTrue(receipt.ok, receipt.message)
        return self.workspace.get_page(receipt.page_id), receipt

    def _state(self, page_id):
        params = self.workspace.get_page(page_id).provenance["params"]
        state = params.get("local_enhancement")
        return copy.deepcopy(state) if isinstance(state, dict) else None

    def _update_state(self, page_id, mutator):
        info = self.enh_runtime.editing_context(page_id=page_id, create=True)
        self.assertIsNotNone(info)
        state = info["state"]
        mutator(state)
        receipt = self.workspace.update_page_params(
            page_id, {"local_enhancement": state}, recompute=False
        )
        self.assertTrue(receipt.ok, receipt.message)
        return self._state(page_id)

    def _publish_display_style(self, payload):
        instance = self.runtime.active_instance("builtin.display_controls")
        self.assertIsNotNone(instance)
        instance.context.publish("builtin.display_controls.style_changed", payload)

    def _menu_contribution(self, item_id):
        return next(
            item
            for item in self.enh_ctx.contributions(EXT_UI_SLOTS)
            if getattr(item, "item_id", "") == item_id
        )

    # ------------------------------------------------------------------ ① 新页继承
    def test_new_display_page_inherits_source_enhancement_state_with_deferred_locks(self):
        workspace, _data, _canvas = self.boot()
        source, _receipt = self._make_page(
            "test.gap:volume3d",
            {"frame_index": 0},
            title="来源三维页",
            open_view=True,
            activate=True,
        )
        region = self.enh_runtime.add_region()
        self.assertIsNotNone(region)
        self.assertTrue(self.enh_runtime.toggle_lock(True))
        source_state = self._state(source.page_id)
        self.assertEqual(len(source_state["regions"]), 1)
        self.assertIsNotNone(source_state["regions"][0].get("locked_range"))
        rid = source_state["regions"][0]["region_id"]

        derived, _r2 = self._make_page(
            "test.gap:map2d",
            {"slice_info": {"axis": 2, "index": 0}, "source_page_id": source.page_id},
            title="派生二维页",
            open_view=False,
            activate=False,
            parent_page_id=source.page_id,
        )
        derived_state = self._state(derived.page_id)
        self.assertIsNotNone(derived_state)
        self.assertEqual(len(derived_state["regions"]), 1)
        inherited_region = derived_state["regions"][0]
        self.assertEqual(inherited_region["region_id"], rid)
        self.assertEqual(tuple(inherited_region["bounds"]), tuple(source_state["regions"][0]["bounds"]))
        self.assertEqual(inherited_region["style"], source_state["regions"][0]["style"])
        # 继承把锁定转换为延迟锁定，不沿用旧结果单位。
        self.assertNotIn("locked_range", inherited_region)
        self.assertTrue(inherited_region.get("lock_pending"))
        # 来源页状态不被改写，且副本相互独立。
        self.assertEqual(self._state(source.page_id), source_state)
        derived_state["regions"][0]["bounds"] = (0.0, 1.0, 0.0, 1.0, 0.0, 1.0)
        derived_state["regions"][0]["volume_bounds"] = (0.0, 1.0, 0.0, 1.0, 0.0, 1.0)
        workspace.update_page_params(
            derived.page_id, {"local_enhancement": derived_state}, recompute=False
        )
        self.assertEqual(self._state(source.page_id), source_state)

        # 已有增强状态的新页不覆盖。
        existing = {
            "background": new_display_style(levels=(1.0, 2.0, 3.0)),
            "regions": [],
            "revision": 7,
            "next_label": 1,
            "common": False,
        }
        kept, _r3 = self._make_page(
            "test.gap:map2d",
            {
                "slice_info": {"axis": 2, "index": 0},
                "source_page_id": source.page_id,
                "local_enhancement": existing,
            },
            title="已有状态",
            open_view=False,
            activate=False,
            parent_page_id=source.page_id,
        )
        kept_state = self._state(kept.page_id)
        self.assertEqual(kept_state["revision"], 7)
        self.assertEqual(kept_state["regions"], [])

        # 非 2D/3D 显示页不继承。
        curve, _r4 = self._make_page(
            "test.gap:curve1d",
            {"source_page_id": source.page_id},
            title="一维页",
            open_view=False,
            activate=False,
            parent_page_id=source.page_id,
        )
        self.assertIsNone(self._state(curve.page_id))
        custom, _r5 = self._make_page(
            "test.gap:custom",
            {"source_page_id": source.page_id},
            title="自定义页",
            open_view=False,
            activate=False,
            parent_page_id=source.page_id,
        )
        self.assertIsNone(self._state(custom.page_id))

        # 延迟锁定在首个有效结果上结算为该结果自己的实测范围。
        self.enh_runtime.stats.invalidate(derived.page_id)
        fields = self.enh_runtime.display_fields(derived)
        self.assertIsNotNone(fields)
        derived_after = self._state(derived.page_id)
        region_after = derived_after["regions"][0]
        self.assertNotIn("lock_pending", region_after)
        self.assertIsNotNone(region_after.get("locked_range"))
        expected_range = tuple(
            record["data_range"]
            for record in fields["regions"]
            if record["region_id"] == rid
        )[0]
        self.assertEqual(tuple(region_after["locked_range"]), tuple(expected_range))

    # ------------------------------------------------------------------ ③ 右键命中删除
    def test_right_click_2d_hit_targets_region_and_deletes_it(self):
        _workspace, _data, canvas = self.boot()
        page, receipt = self._make_page(
            "test.gap:map2d",
            {"slice_info": {"axis": 2, "index": 0}},
            title="二维增强",
            open_view=True,
            activate=True,
        )
        view_id = receipt.view_id
        region = self.enh_runtime.add_region()
        rid = region["region_id"]
        context = self.enh_runtime.context_for(page)
        bounds = physical_bounds(context, region["bounds"])
        center = ((bounds[0] + bounds[1]) / 2.0, (bounds[2] + bounds[3]) / 2.0)
        viewport = canvas.map_2d_data_to_viewport(view_id, *center)
        self.assertIsNotNone(viewport)
        self.enh_runtime._on_context_menu_requested(
            {
                "view_id": view_id,
                "view_kind": "2d",
                "page_id": page.page_id,
                "viewport_xy": tuple(viewport),
                "data_xy": None,
            }
        )
        target = self.enh_runtime.context_menu_target()
        self.assertIsNotNone(target)
        self.assertEqual(target["region_id"], rid)
        self.assertEqual(target["label"], "R1")
        # 1.x 对齐：点击区域内部仅命中区域删除，不命中色带复制/粘贴。
        self.assertIsNone(target["band_target"])
        action = self._menu_contribution(
            "builtin.local_enhancement:menu_delete_region"
        ).action_factory(self.enh_ctx)
        self.assertEqual(action.text(), "删除增强区域「R1」")
        self.assertTrue(action.objectName())
        self.assertTrue(action.isEnabled())
        action.trigger()
        self.assertEqual(self._state(page.page_id)["regions"], [])

        # 右键空白处不提供删除（禁用动作，不误删当前选中区域）。
        self.enh_runtime._on_context_menu_requested(
            {
                "view_id": view_id,
                "view_kind": "2d",
                "page_id": page.page_id,
                "viewport_xy": tuple(viewport),
                "data_xy": (123.0, 456.0),
            }
        )
        target2 = self.enh_runtime.context_menu_target()
        self.assertIsNone(target2["region_id"])
        outside_action = self._menu_contribution(
            "builtin.local_enhancement:menu_delete_region"
        ).action_factory(self.enh_ctx)
        self.assertFalse(outside_action.isEnabled())
        self.assertEqual(outside_action.text(), "删除增强区域")
        self.enh_runtime._on_context_menu_closed()

    def test_right_click_3d_projection_hit_targets_box_region(self):
        _workspace, _data, canvas = self.boot()
        page, receipt = self._make_page(
            "test.gap:volume3d",
            {"frame_index": 0},
            title="三维增强",
            open_view=True,
            activate=True,
        )
        view_id = receipt.view_id
        region = self.enh_runtime.add_region()
        rid = region["region_id"]
        context = self.enh_runtime.context_for(page)
        bounds = physical_bounds(context, region["bounds"])
        center = (
            (bounds[0] + bounds[1]) / 2.0,
            (bounds[2] + bounds[3]) / 2.0,
            (bounds[4] + bounds[5]) / 2.0,
        )
        world = canvas.map_3d_data_to_world(view_id, center)
        self.assertIsNotNone(world)
        display = canvas.map_3d_world_to_display(view_id, world)
        self.assertIsNotNone(display)
        self.enh_runtime._on_context_menu_requested(
            {
                "view_id": view_id,
                "view_kind": "3d",
                "page_id": page.page_id,
                "viewport_xy": (float(display[0]), float(display[1])),
                "data_xy": None,
            }
        )
        target = self.enh_runtime.context_menu_target()
        self.assertIsNotNone(target)
        self.assertEqual(target["region_id"], rid)
        action = self._menu_contribution(
            "builtin.local_enhancement:menu_delete_region"
        ).action_factory(self.enh_ctx)
        self.assertEqual(action.text(), "删除增强区域「R1」")
        action.trigger()
        self.assertEqual(self._state(page.page_id)["regions"], [])
        # 远离盒体的点不应命中。
        self.enh_runtime._on_context_menu_requested(
            {
                "view_id": view_id,
                "view_kind": "3d",
                "page_id": page.page_id,
                "viewport_xy": (-5000.0, -5000.0),
                "data_xy": None,
            }
        )
        self.assertIsNone(self.enh_runtime.context_menu_target()["region_id"])
        self.enh_runtime._on_context_menu_closed()

    # ------------------------------------------------------------------ ② 色带复制 / 粘贴
    def test_copy_paste_color_band_only_replaces_target_levels_and_keeps_locks(self):
        _workspace, _data, canvas = self.boot()
        page, _receipt = self._make_page(
            "test.gap:map2d",
            {"slice_info": {"axis": 2, "index": 0}},
            title="色带测试",
            open_view=True,
            activate=True,
        )
        first = self.enh_runtime.add_region()
        second = self.enh_runtime.add_region()
        id1, id2 = first["region_id"], second["region_id"]

        def seed(state):
            state["regions"][0]["style"] = new_display_style(
                levels=(10.0, 60.0, 90.0), opacity_mode="sigmoid"
            )
            state["regions"][1]["style"] = new_display_style(
                levels=(0.0, 50.0, 100.0), opacity_mode="对数"
            )
            state["regions"][1]["locked_range"] = (29.0, 94.0)

        seeded = self._update_state(page.page_id, seed)
        background_before = copy.deepcopy(seeded["background"])
        revision_before = int(seeded["revision"])
        self.assertTrue(self.enh_runtime.copy_color_band(("region", id1)))
        clipboard = self.enh_runtime.color_band_clipboard
        self.assertEqual(clipboard["levels"], (10.0, 60.0, 90.0))
        self.assertEqual(clipboard["source"], "R1")
        self.assertTrue(self.enh_runtime.paste_color_band(("region", id2)))
        after = self._state(page.page_id)
        target_region = next(r for r in after["regions"] if r["region_id"] == id2)
        source_region = next(r for r in after["regions"] if r["region_id"] == id1)
        self.assertEqual(tuple(target_region["style"]["levels"]), (10.0, 60.0, 90.0))
        # 透明度映射与锁定范围属于目标对象，粘贴不覆盖；其他对象不变。
        self.assertEqual(target_region["style"]["opacity_mode"], "对数")
        self.assertEqual(tuple(target_region["locked_range"]), (29.0, 94.0))
        self.assertEqual(after["background"], background_before)
        self.assertEqual(source_region["style"]["levels"], (10.0, 60.0, 90.0))
        self.assertGreater(int(after["revision"]), revision_before)
        # 相同色带重复粘贴无变化。
        self.assertFalse(self.enh_runtime.paste_color_band(("region", id2)))
        # 空剪贴板粘贴为无操作。
        self.enh_runtime._color_band_clipboard = None
        self.assertFalse(self.enh_runtime.paste_color_band(("region", id2)))
        # 背景 -> 区域：背景保持，区域更新。
        self.assertTrue(self.enh_runtime.copy_color_band(("background", None)))
        self.assertEqual(self.enh_runtime.color_band_clipboard["source"], "背景")
        self.assertTrue(self.enh_runtime.paste_color_band(("region", id1)))
        after2 = self._state(page.page_id)
        first_region = next(r for r in after2["regions"] if r["region_id"] == id1)
        self.assertEqual(tuple(first_region["style"]["levels"]), tuple(background_before["levels"]))
        self.assertEqual(after2["background"], background_before)
        # 当前目标解析：选中区域 / 全部显示 / 背景。
        self.assertTrue(self.enh_runtime.select_target(id2))
        fresh = self._state(page.page_id)
        self.assertEqual(self.enh_runtime.current_color_band_target(fresh), ("region", id2))
        self.assertTrue(self.enh_runtime.select_target("__show_all__"))
        fresh = self._state(page.page_id)
        self.assertEqual(self.enh_runtime.current_color_band_target(fresh), ("background", None))
        self.assertTrue(self.enh_runtime.select_target(""))
        fresh = self._state(page.page_id)
        self.assertEqual(self.enh_runtime.current_color_band_target(fresh), ("background", None))
        del canvas

    def test_paste_background_without_enhancement_state_updates_display_style_only(self):
        _workspace, _data, _canvas = self.boot()
        page, _receipt = self._make_page(
            "test.gap:map2d",
            {"slice_info": {"axis": 2, "index": 0}},
            title="无状态页",
            open_view=True,
            activate=True,
        )
        self.assertIsNone(self._state(page.page_id))
        self.enh_runtime._color_band_clipboard = {
            "levels": (20.0, 70.0, 90.0),
            "source": "R1",
        }
        self.assertTrue(self.enh_runtime.paste_color_band(("background", None)))
        params = self.workspace.get_page(page.page_id).provenance["params"]
        self.assertNotIn("local_enhancement", params)
        self.assertEqual(tuple(params["display_style"]["levels"]), (20.0, 70.0, 90.0))


    def test_canvas_open_context_menu_builds_real_enhancement_actions(self):
        _workspace, _data, canvas = self.boot()
        page, receipt = self._make_page(
            "test.gap:map2d",
            {"slice_info": {"axis": 2, "index": 0}},
            title="真实菜单页",
            open_view=True,
            activate=True,
        )
        view_id = receipt.view_id
        region = self.enh_runtime.add_region()
        rid = region["region_id"]
        context = self.enh_runtime.context_for(page)
        bounds = physical_bounds(context, region["bounds"])
        center = ((bounds[0] + bounds[1]) / 2.0, (bounds[2] + bounds[3]) / 2.0)
        viewport = canvas.map_2d_data_to_viewport(view_id, *center)
        self.assertIsNotNone(viewport)
        canvas_instance = self.runtime.active_instance("builtin.canvas")
        self.assertIsNotNone(canvas_instance)
        canvas_service = canvas_instance.plugin._service
        menu = canvas_service.open_context_menu(view_id, None, tuple(viewport), execute=False)
        try:
            self.assertIsNotNone(menu)
            actions = list(menu.actions())
            texts = [action.text() for action in actions if action.text()]
            # 1.x 对齐：点击区域内部（非色带）不出现色带复制/粘贴，且按「删除 → 添加 → 显示全部」顺序展示。
            self.assertNotIn("复制色带", texts)
            self.assertNotIn("粘贴色带", texts)
            self.assertIn("添加局部增强区域", texts)
            self.assertIn("删除增强区域「R1」", texts)
            self.assertIn("显示全部增强区域", texts)
            self.assertLess(texts.index("删除增强区域「R1」"), texts.index("添加局部增强区域"))
            self.assertNotIn("锁定/解锁增强范围", texts)
            show_all_action = next(
                action for action in actions if action.text() == "显示全部增强区域"
            )
            self.assertTrue(show_all_action.isCheckable())
            self.assertFalse(show_all_action.isChecked())
            self.assertTrue(show_all_action.isEnabled())
            show_all_action.trigger()
            self.assertTrue(self._state(page.page_id)["show_all_regions"])
            self.assertTrue((self.enh_runtime.card_state() or {}).get("show_all"))
            delete_action = next(
                action for action in actions
                if action.text() == "删除增强区域「R1」"
            )
            delete_action.trigger()
            self.assertEqual(self._state(page.page_id)["regions"], [])
            self.assertNotIn(rid, [r["region_id"] for r in self._state(page.page_id)["regions"]])
        finally:
            canvas_service.close_context_menu()

    # ------------------------------------------------------------------ ④ 显示控件联动
    def test_display_controls_style_event_commits_to_selected_target_and_show_all(self):
        _workspace, _data, _canvas = self.boot()
        page, _receipt = self._make_page(
            "test.gap:map2d",
            {"slice_info": {"axis": 2, "index": 0}},
            title="联动页",
            open_view=True,
            activate=True,
        )
        first = self.enh_runtime.add_region()
        second = self.enh_runtime.add_region()
        id1, id2 = first["region_id"], second["region_id"]
        seeded = self._update_state(
            page.page_id,
            lambda state: (
                state["regions"][0].__setitem__(
                    "style", new_display_style(levels=(1.0, 2.0, 3.0))
                ),
                state["regions"][1].__setitem__(
                    "style", new_display_style(levels=(4.0, 5.0, 6.0))
                ),
            ),
        )
        background_before = copy.deepcopy(seeded["background"])
        sync_events = []
        commit_events = []
        self.enh_ctx.subscribe(
            "builtin.local_enhancement.display_style_sync",
            lambda payload: sync_events.append(dict(payload)),
        )
        self.enh_ctx.subscribe(
            "builtin.local_enhancement.display_style_committed",
            lambda payload: commit_events.append(dict(payload)),
        )
        self.assertTrue(self.enh_runtime.select_target(id2))
        self.assertTrue(sync_events)
        self.assertEqual(sync_events[-1]["target"], ["region", id2])
        self.assertEqual(tuple(sync_events[-1]["style"]["levels"]), (4.0, 5.0, 6.0))
        # 显示控件卡片提交：只写入当前选中的区域，背景与另一区域不变。
        incoming = new_display_style(levels=(20.0, 70.0, 90.0), opacity_mode="对数")
        self._publish_display_style(
            {"page_id": page.page_id, "style": incoming, "colormap": "viridis"}
        )
        after = self._state(page.page_id)
        region2 = next(r for r in after["regions"] if r["region_id"] == id2)
        region1 = next(r for r in after["regions"] if r["region_id"] == id1)
        self.assertEqual(tuple(region2["style"]["levels"]), (20.0, 70.0, 90.0))
        self.assertEqual(region2["style"]["opacity_mode"], "对数")
        self.assertEqual(tuple(region1["style"]["levels"]), (1.0, 2.0, 3.0))
        self.assertEqual(after["background"], background_before)
        self.assertTrue(commit_events)
        # 全部显示下调节：统一写入背景、全部区域与 common_style（若启用）。
        self.assertTrue(self.enh_runtime.select_target("__show_all__"))
        show_style = new_display_style(levels=(30.0, 60.0, 80.0))
        self._publish_display_style({"page_id": page.page_id, "style": show_style})
        after_show = self._state(page.page_id)
        self.assertEqual(tuple(after_show["background"]["levels"]), (30.0, 60.0, 80.0))
        for region in after_show["regions"]:
            self.assertEqual(tuple(region["style"]["levels"]), (30.0, 60.0, 80.0))
        self._update_state(page.page_id, lambda state: state.__setitem__("common", True))
        common_style = new_display_style(levels=(35.0, 65.0, 85.0))
        self._publish_display_style({"page_id": page.page_id, "style": common_style})
        after_common = self._state(page.page_id)
        self.assertEqual(
            tuple(after_common["common_style"]["levels"]), (35.0, 65.0, 85.0)
        )

    def test_context_menu_color_band_actions_track_hit_target_and_clipboard(self):
        _workspace, _data, canvas = self.boot()
        page, receipt = self._make_page(
            "test.gap:map2d",
            {"slice_info": {"axis": 2, "index": 0}},
            title="菜单页",
            open_view=True,
            activate=True,
        )
        view_id = receipt.view_id
        first = self.enh_runtime.add_region()
        second = self.enh_runtime.add_region()
        id1, id2 = first["region_id"], second["region_id"]
        def seed(state):
            state["regions"][0]["style"] = new_display_style(levels=(11.0, 61.0, 91.0))
            state["regions"][1]["style"] = new_display_style(levels=(0.0, 50.0, 100.0))
            # 让两个区域不重叠，右键点各自中心时命中明确。
            state["regions"][1]["bounds"] = (2.5, 3.0, 0.0, 0.5)

        self._update_state(page.page_id, seed)
        from PyQt5.QtWidgets import QMenu

        # 无右键上下文时增强区菜单工厂仍返回带 objectName 的动作（程序化兜底）；
        # 色带复制/粘贴未命中色带时不插入任何菜单项（G4-017）。
        for item_id in (
            "builtin.local_enhancement:menu_add_region",
            "builtin.local_enhancement:menu_delete_region",
            "builtin.local_enhancement:menu_show_all_regions",
        ):
            action = self._menu_contribution(item_id).action_factory(self.enh_ctx)
            self.assertIsNotNone(action, item_id)
            self.assertTrue(action.objectName(), item_id)

        def fill_band_menu(menu):
            factories = [
                self._menu_contribution(item_id).widget_factory
                for item_id in (
                    "builtin.local_enhancement:menu_copy_color_band",
                    "builtin.local_enhancement:menu_paste_color_band",
                )
            ]
            for factory in factories:
                self.assertIsNone(factory(menu, self.enh_ctx))
            return [action for action in menu.actions() if action.text()]

        no_context_menu = QMenu()
        self.assertEqual(fill_band_menu(no_context_menu), [])
        no_context_menu.deleteLater()

        def open_on_region(region, *, on_colorbar=True):
            context = self.enh_runtime.context_for(page)
            bounds = physical_bounds(context, region["bounds"])
            center = ((bounds[0] + bounds[1]) / 2.0, (bounds[2] + bounds[3]) / 2.0)
            viewport = canvas.map_2d_data_to_viewport(view_id, *center)
            self.assertIsNotNone(viewport)
            payload = {
                "view_id": view_id,
                "view_kind": "2d",
                "page_id": page.page_id,
                "viewport_xy": tuple(viewport),
                "data_xy": center,
            }
            if on_colorbar:
                band = ("region", region["region_id"])
                payload["band_target"] = band
                payload["hit_object"] = {"kind": "colorbar", "band_target": band}
            else:
                payload["hit_object"] = {"kind": "plot", "band_target": None}
            self.enh_runtime._on_context_menu_requested(payload)

        # 1.x 对齐：点击普通图像/区域内部（非色带）不出现色带复制/粘贴。
        self.assertTrue(self.enh_runtime.select_target("__show_all__"))
        state_now = self._state(page.page_id)
        open_on_region(
            next(r for r in state_now["regions"] if r["region_id"] == id1),
            on_colorbar=False,
        )
        plot_menu = QMenu()
        self.assertEqual(fill_band_menu(plot_menu), [])
        plot_menu.deleteLater()

        # 右键命中色带时出现复制/粘贴并可在区域色带间传递。
        open_on_region(next(r for r in state_now["regions"] if r["region_id"] == id1))
        hit_menu = QMenu()
        hit_actions = fill_band_menu(hit_menu)
        self.assertEqual([a.text() for a in hit_actions[:2]], ["复制色带", "粘贴色带"])
        copy_action, paste_action = hit_actions[0], hit_actions[1]
        self.assertTrue(copy_action.isEnabled())
        self.assertFalse(paste_action.isEnabled())
        copy_action.trigger()
        self.assertEqual(
            self.enh_runtime.color_band_clipboard["levels"], (11.0, 61.0, 91.0)
        )
        hit_menu.deleteLater()
        open_on_region(next(r for r in state_now["regions"] if r["region_id"] == id2))
        paste_menu = QMenu()
        paste_actions = fill_band_menu(paste_menu)
        paste_action = paste_actions[1]
        self.assertEqual(paste_action.text(), "粘贴色带")
        self.assertTrue(paste_action.isEnabled())
        paste_action.trigger()
        paste_menu.deleteLater()
        updated = self._state(page.page_id)
        region2 = next(r for r in updated["regions"] if r["region_id"] == id2)
        self.assertEqual(tuple(region2["style"]["levels"]), (11.0, 61.0, 91.0))
        self.enh_runtime._on_context_menu_closed()

    # ------------------------------------------------------------------ ④ 显示控件 ↔ 局部增强（事件双向同步）
    def test_display_controls_service_routes_region_edit_and_restores_background(self):
        _workspace, _data, _canvas = self.boot()
        page, _receipt = self._make_page(
            "test.gap:map2d",
            {"slice_info": {"axis": 2, "index": 0}},
            title="外部目标页",
            open_view=True,
            activate=True,
        )
        first = self.enh_runtime.add_region()
        second = self.enh_runtime.add_region()
        id1, id2 = first["region_id"], second["region_id"]

        def seed(state):
            state["regions"][0]["style"] = new_display_style(levels=(1.0, 2.0, 3.0))
            state["regions"][1]["style"] = new_display_style(levels=(4.0, 5.0, 6.0))

        seeded = self._update_state(page.page_id, seed)
        background_before = copy.deepcopy(seeded["background"])
        params_before = copy.deepcopy(self.workspace.get_page(page.page_id).provenance["params"])
        display_style_before = copy.deepcopy(params_before.get("display_style"))

        controls = self.runtime.services.lookup("builtin.display_controls.state")
        self.assertIsNotNone(controls)
        self.assertTrue(self.enh_runtime.select_target(id2))
        external = controls.external_display_target(page.page_id)
        self.assertIsNotNone(external)
        self.assertEqual(external.descriptor(), ("region", id2))
        self.assertEqual(tuple(controls.display_style(page.page_id)["levels"]), (4.0, 5.0, 6.0))

        # 区域选中时在卡片改色阶：只提交选中区域，不写页面级 display_style。
        controls.set_levels(page.page_id, 21.0, 71.0, 91.0)
        after = self._state(page.page_id)
        region2 = next(r for r in after["regions"] if r["region_id"] == id2)
        region1 = next(r for r in after["regions"] if r["region_id"] == id1)
        self.assertEqual(tuple(region2["style"]["levels"]), (21.0, 71.0, 91.0))
        self.assertEqual(tuple(region1["style"]["levels"]), (1.0, 2.0, 3.0))
        self.assertEqual(after["background"], background_before)
        params_after = self.workspace.get_page(page.page_id).provenance["params"]
        self.assertEqual(params_after.get("display_style"), display_style_before)
        self.assertEqual(
            tuple(controls.display_style(page.page_id)["levels"]), (21.0, 71.0, 91.0)
        )

        # 切回背景：外部目标清除，恢复页面级 display_style 写入。
        self.assertTrue(self.enh_runtime.select_target(""))
        self.assertIsNone(controls.external_display_target(page.page_id))
        controls.set_levels(page.page_id, 31.0, 61.0, 81.0)
        params_bg = self.workspace.get_page(page.page_id).provenance["params"]
        self.assertIn("display_style", params_bg)
        self.assertEqual(tuple(params_bg["display_style"]["levels"]), (31.0, 61.0, 81.0))
        state_after_bg = self._state(page.page_id)
        self.assertEqual(
            tuple(state_after_bg["background"]["levels"]), (31.0, 61.0, 81.0)
        )

    def test_display_controls_show_all_and_common_commit_targets(self):
        _workspace, _data, _canvas = self.boot()
        page, _receipt = self._make_page(
            "test.gap:map2d",
            {"slice_info": {"axis": 2, "index": 0}},
            title="全部显示页",
            open_view=True,
            activate=True,
        )
        first = self.enh_runtime.add_region()
        second = self.enh_runtime.add_region()
        id1, id2 = first["region_id"], second["region_id"]
        controls = self.runtime.services.lookup("builtin.display_controls.state")
        self.assertIsNotNone(controls)

        self.assertTrue(self.enh_runtime.select_target("__show_all__"))
        external = controls.external_display_target(page.page_id)
        self.assertIsNotNone(external)
        self.assertEqual(external.descriptor(), ("show_all", None))
        controls.set_levels(page.page_id, 33.0, 63.0, 83.0)
        after_show = self._state(page.page_id)
        self.assertEqual(tuple(after_show["background"]["levels"]), (33.0, 63.0, 83.0))
        for region in after_show["regions"]:
            self.assertEqual(tuple(region["style"]["levels"]), (33.0, 63.0, 83.0))
        params = self.workspace.get_page(page.page_id).provenance["params"]
        self.assertIn("display_style", params)
        self.assertEqual(tuple(params["display_style"]["levels"]), (33.0, 63.0, 83.0))

        # 启用 common 后选中区域：只写 common_style，背景与页面样式不变。
        self._update_state(page.page_id, lambda state: state.__setitem__("common", True))
        self.assertTrue(self.enh_runtime.select_target(id1))
        external = controls.external_display_target(page.page_id)
        self.assertIsNotNone(external)
        self.assertEqual(external.descriptor(), ("common", id1))
        controls.set_levels(page.page_id, 35.0, 65.0, 85.0)
        after_common = self._state(page.page_id)
        self.assertEqual(
            tuple(after_common["common_style"]["levels"]), (35.0, 65.0, 85.0)
        )
        self.assertEqual(tuple(after_common["background"]["levels"]), (33.0, 63.0, 83.0))
        params_common = self.workspace.get_page(page.page_id).provenance["params"]
        self.assertEqual(
            tuple(params_common["display_style"]["levels"]), (33.0, 63.0, 83.0)
        )
        del id2


if __name__ == "__main__":
    unittest.main()
