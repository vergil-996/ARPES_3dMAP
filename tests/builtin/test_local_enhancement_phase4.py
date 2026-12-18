# -*- coding: utf-8 -*-
"""Phase 4 局部增强与显示控制：全局锁定、右键菜单、色带置顶/缺席与区域上限（G4-015/016/017/020、G3-013）。"""
from __future__ import annotations

import copy
import json
import os
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("MPLBACKEND", "Agg")

import numpy as np

from bandscope.contracts.plugin import PluginOrigin
from bandscope.contracts.services import (
    CORE_CANVAS,
    CORE_DATA,
    CORE_WORKSPACE,
    EXT_AGENT_TOOLS,
    EXT_UI_SLOTS,
)
from bandscope.core.display_style import new_display_style
from bandscope.core.local_enhancement import physical_bounds
from bandscope.kernel.lifecycle import KernelRuntime
from bandscope.builtin.local_enhancement import state as state_module
from tests.builtin.test_canvas_helpers import ensure_app
from tests.builtin.test_local_enhancement_gaps import _GapPagesPlugin
from tests.integration._v2_slice_support import write_synthetic_4d


def process_events(app, rounds=2):
    for _ in range(rounds):
        app.processEvents()


class LocalEnhancementPhase4Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="bandscope-enh-p4-")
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
        load = self.data.load_source(str(fixture["path"]), display_name="合成 4D")
        self.assertTrue(load.ok, load.message)
        self.source_id = load.source_id
        self.fixture = fixture
        return self.workspace, self.data, self.canvas

    def _make_page(self, page_kind, params, *, title="测试页", open_view=True, activate=True):
        receipt = self.workspace.create_page(
            page_kind,
            source_id=self.source_id,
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

    def _menu_contribution(self, item_id):
        return next(
            item
            for item in self.enh_ctx.contributions(EXT_UI_SLOTS)
            if getattr(item, "item_id", "") == item_id
        )

    def _canvas_service(self):
        instance = self.runtime.active_instance("builtin.canvas")
        self.assertIsNotNone(instance)
        return instance.plugin._service

    def _make_card(self):
        contribution = self._menu_card_contribution()
        card = contribution.widget_factory(None, self.enh_ctx)
        self.assertIsNotNone(card)
        self.addCleanup(card.deleteLater)
        card.sync_from_runtime()
        return card

    def _menu_card_contribution(self):
        return next(
            item
            for item in self.enh_ctx.contributions(EXT_UI_SLOTS)
            if getattr(item, "item_id", "") == "anchor:card.display_target"
        )

    def _open_menu(self, view_id, viewport):
        service = self._canvas_service()
        menu = service.open_context_menu(view_id, None, tuple(viewport), execute=False)
        self.assertIsNotNone(menu)
        self.addCleanup(service.close_context_menu)
        self.addCleanup(menu.deleteLater)
        return menu

    def _center_viewport(self, canvas, page, region):
        context = self.enh_runtime.context_for(page)
        bounds = physical_bounds(context, region["bounds"])
        count = len(bounds) // 2
        center = tuple((bounds[2 * i] + bounds[2 * i + 1]) / 2.0 for i in range(count))
        return canvas.map_2d_data_to_viewport(
            self.workspace.list_views()[0].view_id, *center[:2]
        ) if count == 2 else None

    # ------------------------------------------------------------------ G4-015 / G3-013 全局锁定
    def test_global_lock_freezes_background_and_each_region_under_show_all(self):
        workspace, _data, _canvas = self.boot()
        page, _receipt = self._make_page(
            "test.gap:volume3d", {"frame_index": 0}, title="锁定三维页"
        )

        def seed(state):
            state["regions"][0]["bounds"] = (0.0, 1.0, 0.0, 1.0, 0.0, 1.0)
            state["regions"][1]["bounds"] = (2.0, 3.0, 1.0, 2.0, 2.0, 4.0)

        self.assertIsNotNone(self.enh_runtime.add_region())
        self.assertIsNotNone(self.enh_runtime.add_region())
        # 两个区域用不同样式与样本范围，避免范围碰巧相同。
        self._update_state(
            page.page_id,
            lambda state: (
                seed(state),
                state["regions"][0].__setitem__(
                    "style", new_display_style(levels=(10.0, 50.0, 90.0))
                ),
                state["regions"][1].__setitem__(
                    "style", new_display_style(levels=(20.0, 60.0, 80.0))
                ),
            ),
        )
        described = self.enh_runtime.describe(page)
        self.assertIsNotNone(described)
        expected_bg = tuple(described["background_range"])
        expected_regions = {
            record["region_id"]: tuple(record["data_range"])
            for record in described["regions"]
        }
        self.assertNotEqual(
            expected_regions[list(expected_regions)[0]],
            expected_regions[list(expected_regions)[1]],
        )

        card = self._make_card()
        self.assertEqual(card.lock_button.accessibleName(), "锁定全部强度范围")
        self.assertIn("背景与所有增强区域", card.lock_button.toolTip())

        self.assertTrue(self.enh_runtime.toggle_lock(True))
        state = self._state(page.page_id)
        self.assertEqual(tuple(state["background_locked_range"]), expected_bg)
        for region in state["regions"]:
            self.assertEqual(
                tuple(region["locked_range"]), expected_regions[region["region_id"]]
            )
        card.sync_from_runtime()
        self.assertTrue(card.lock_button.isEnabled())
        self.assertTrue(card.lock_button.isChecked())
        self.assertEqual(card.lock_button.property("buttonKind"), "primary")
        self.assertTrue((self.enh_runtime.card_state() or {}).get("locked"))

        # 「全部显示」下锁定按钮仍可用、保持勾选；可切换解锁再锁定。
        self.assertTrue(self.enh_runtime.select_target("__show_all__"))
        card.sync_from_runtime()
        self.assertTrue(card.lock_button.isEnabled())
        self.assertTrue(card.lock_button.isChecked())
        self.assertTrue((self.enh_runtime.card_state() or {}).get("show_all"))
        card.lock_button.setChecked(False)
        unlocked = self._state(page.page_id)
        self.assertNotIn("background_locked_range", unlocked)
        for region in unlocked["regions"]:
            self.assertIsNone(region.get("locked_range"))
        card.sync_from_runtime()
        self.assertFalse(card.lock_button.isChecked())
        self.assertEqual(card.lock_button.property("buttonKind"), "secondary")
        self.assertFalse((self.enh_runtime.card_state() or {}).get("locked"))

        card.lock_button.setChecked(True)
        relocked = self._state(page.page_id)
        self.assertIsNotNone(relocked.get("background_locked_range"))
        for region in relocked["regions"]:
            self.assertIsNotNone(region.get("locked_range"))
        self.assertTrue(relocked["show_all_regions"])

        # 删除区域释放全局锁（背景与剩余区域一并解锁）。
        first_id = relocked["regions"][0]["region_id"]
        self.assertTrue(self.enh_runtime.delete_region(first_id))
        after_delete = self._state(page.page_id)
        self.assertNotIn("background_locked_range", after_delete)
        for region in after_delete["regions"]:
            self.assertIsNone(region.get("locked_range"))
        card.sync_from_runtime()
        self.assertFalse(card.lock_button.isChecked())
        self.assertFalse((self.enh_runtime.card_state() or {}).get("locked"))
        del workspace

    def test_background_only_lock_and_agent_tool_match_ui_state(self):
        _workspace, _data, _canvas = self.boot()
        page, _receipt = self._make_page(
            "test.gap:map2d",
            {"slice_info": {"axis": 2, "index": 0}},
            title="纯背景锁定页",
        )
        self.assertIsNone(self._state(page.page_id))
        card = self._make_card()
        self.assertTrue(card.lock_button.isEnabled())
        card.lock_button.setChecked(True)
        state = self._state(page.page_id)
        self.assertIsNotNone(state)
        self.assertEqual(state["regions"], [])
        self.assertIsNotNone(state.get("background_locked_range"))
        locked_range = tuple(state["background_locked_range"])
        self.assertTrue((self.enh_runtime.card_state() or {}).get("locked"))

        # 背景锁定生效于显示解析（不再按每帧实测值）。
        context = self.enh_runtime.context_for(page)
        probe = copy.deepcopy(state)
        probe["background_locked_range"] = (1.0, 50.0)
        fields = state_module.resolve_display_fields(context, probe)
        self.assertIsNotNone(fields)
        self.assertEqual(tuple(fields["background_range"]), (1.0, 50.0))
        live_fields = self.enh_runtime.display_fields(page)
        self.assertIsNotNone(live_fields)
        self.assertEqual(tuple(live_fields["background_range"]), locked_range)

        # Agent 工具与 UI 锁按钮共享同一全局状态。
        tools = {
            tool.tool_id: tool
            for tool in self.enh_ctx.contributions(EXT_AGENT_TOOLS)
            if getattr(tool, "tool_id", "").startswith("builtin.local_enhancement:")
        }
        lock_tool = tools["builtin.local_enhancement:toggle_lock"]
        self.assertIn("全部强度范围", lock_tool.description_plain)
        result = lock_tool.handler({"locked": False})
        self.assertTrue(result["ok"], result)
        self.assertNotIn("background_locked_range", self._state(page.page_id))
        card.sync_from_runtime()
        self.assertFalse(card.lock_button.isChecked())
        result = lock_tool.handler({})
        self.assertTrue(result["ok"], result)
        self.assertTrue((self.enh_runtime.card_state() or {}).get("locked"))
        listed = tools["builtin.local_enhancement:list_regions"].handler({})
        self.assertTrue(listed["locked"])
        card.sync_from_runtime()
        self.assertTrue(card.lock_button.isChecked())
        self.assertTrue(card.lock_button.isEnabled())

    # ------------------------------------------------------------------ G4-016 右键菜单
    def test_context_menu_labels_delete_absence_and_show_all_state(self):
        _workspace, _data, canvas = self.boot()
        page, receipt = self._make_page(
            "test.gap:map2d",
            {"slice_info": {"axis": 2, "index": 0}},
            title="右键菜单行为",
        )
        view_id = receipt.view_id
        # 无区域页：显示全部增强区域禁用，删除项不出现。
        context = self.enh_runtime.context_for(page)
        axis_min = (
            float(context["coords"]["X"][0]),
            float(context["coords"]["Y"][0]),
        )
        corner_viewport = canvas.map_2d_data_to_viewport(view_id, *axis_min)
        self.assertIsNotNone(corner_viewport)
        menu = self._open_menu(view_id, corner_viewport)
        texts = [action.text() for action in menu.actions() if action.text()]
        # 1.x 对齐：普通绘图区右键不出现色带复制/粘贴。
        self.assertNotIn("复制色带", texts)
        self.assertNotIn("粘贴色带", texts)
        self.assertIn("添加局部增强区域", texts)
        self.assertIn("显示全部增强区域", texts)
        self.assertFalse(any(text.startswith("删除增强区域") for text in texts))
        show_all_action = next(
            action for action in menu.actions() if action.text() == "显示全部增强区域"
        )
        self.assertTrue(show_all_action.isCheckable())
        self.assertFalse(show_all_action.isEnabled())
        self._canvas_service().close_context_menu()

        region = self.enh_runtime.add_region()
        rid = region["region_id"]
        bounds = physical_bounds(self.enh_runtime.context_for(page), region["bounds"])
        center = ((bounds[0] + bounds[1]) / 2.0, (bounds[2] + bounds[3]) / 2.0)
        viewport = canvas.map_2d_data_to_viewport(view_id, *center)
        menu = self._open_menu(view_id, viewport)
        actions = list(menu.actions())
        texts = [action.text() for action in actions if action.text()]
        self.assertIn("删除增强区域「R1」", texts)
        self.assertNotIn("锁定/解锁增强范围", texts)
        show_all_action = next(
            action for action in actions if action.text() == "显示全部增强区域"
        )
        self.assertTrue(show_all_action.isEnabled())
        self.assertFalse(show_all_action.isChecked())
        self.assertTrue(self.enh_runtime.select_target("__show_all__"))
        self._canvas_service().close_context_menu()
        menu2 = self._open_menu(view_id, viewport)
        checked_action = next(
            action for action in menu2.actions() if action.text() == "显示全部增强区域"
        )
        self.assertTrue(checked_action.isChecked())
        self.assertTrue(checked_action.isEnabled())
        self._canvas_service().close_context_menu()

        # 右键空白处（域内但未命中区域）：无删除项。
        self.assertTrue(self.enh_runtime.select_target("__show_all__"))
        blank_point = (
            float(context["coords"]["X"][-1]),
            float(context["coords"]["Y"][-1]),
        )
        blank_viewport = canvas.map_2d_data_to_viewport(view_id, *blank_point)
        self.assertIsNotNone(blank_viewport)
        menu3 = self._open_menu(view_id, blank_viewport)
        texts3 = [action.text() for action in menu3.actions() if action.text()]
        self.assertFalse(any(text.startswith("删除增强区域") for text in texts3))
        self.assertIn("添加局部增强区域", texts3)
        self.assertIn("显示全部增强区域", texts3)
        self._canvas_service().close_context_menu()

        # 3D 投影命中区域：删除项带区域 label。
        volume, volume_receipt = self._make_page(
            "test.gap:volume3d", {"frame_index": 0}, title="三维右键菜单"
        )
        vregion = self.enh_runtime.add_region()
        vcontext = self.enh_runtime.context_for(volume)
        vbounds = physical_bounds(vcontext, vregion["bounds"])
        vcenter = (
            (vbounds[0] + vbounds[1]) / 2.0,
            (vbounds[2] + vbounds[3]) / 2.0,
            (vbounds[4] + vbounds[5]) / 2.0,
        )
        world = canvas.map_3d_data_to_world(volume_receipt.view_id, vcenter)
        display = canvas.map_3d_world_to_display(volume_receipt.view_id, world)
        vmenu = self._open_menu(volume_receipt.view_id, (float(display[0]), float(display[1])))
        vtexts = [action.text() for action in vmenu.actions() if action.text()]
        vlabel = str(vregion.get("label") or vregion.get("name") or "区域")
        self.assertIn(f"删除增强区域「{vlabel}」", vtexts)
        self.assertIn("添加局部增强区域", vtexts)
        self.assertIn("显示全部增强区域", vtexts)
        self.assertNotIn("复制色带", vtexts)
        self.assertNotIn("粘贴色带", vtexts)
        self._canvas_service().close_context_menu()
        del rid

    # ------------------------------------------------------------------ G4-017 色带复制/粘贴
    def test_color_band_actions_top_only_on_hit_and_paste_tracks_clipboard(self):
        _workspace, _data, canvas = self.boot()
        page, receipt = self._make_page(
            "test.gap:map2d",
            {"slice_info": {"axis": 2, "index": 0}},
            title="色带菜单",
        )
        view_id = receipt.view_id
        first = self.enh_runtime.add_region()
        second = self.enh_runtime.add_region()
        id1, id2 = first["region_id"], second["region_id"]

        def seed(state):
            state["regions"][0]["style"] = new_display_style(levels=(11.0, 61.0, 91.0))
            state["regions"][1]["style"] = new_display_style(levels=(0.0, 50.0, 100.0))
            state["regions"][1]["bounds"] = (2.5, 3.0, 0.0, 0.5)

        self._update_state(page.page_id, seed)
        self.assertTrue(self.enh_runtime.select_target("__show_all__"))

        # 域外空白右键：工厂返回 None，菜单不出现复制/粘贴项。
        far_viewport = (-5000.0, -5000.0)
        menu = self._open_menu(view_id, far_viewport)
        far_texts = [action.text() for action in menu.actions() if action.text()]
        self.assertNotIn("复制色带", far_texts)
        self.assertNotIn("粘贴色带", far_texts)
        self._canvas_service().close_context_menu()

        context = self.enh_runtime.context_for(page)
        bounds = physical_bounds(context, first["bounds"])
        center = ((bounds[0] + bounds[1]) / 2.0, (bounds[2] + bounds[3]) / 2.0)
        viewport = canvas.map_2d_data_to_viewport(view_id, *center)
        self.assertIsNotNone(viewport)
        # 点击区域内部（非色带）：不出现色带复制/粘贴。
        menu_plot = self._open_menu(view_id, viewport)
        plot_texts = [action.text() for action in menu_plot.actions() if action.text()]
        self.assertNotIn("复制色带", plot_texts)
        self.assertNotIn("粘贴色带", plot_texts)
        self._canvas_service().close_context_menu()

        # 挂载 2D 区域色带轴并命中色带：复制/粘贴置顶，后接分隔线，且不出现删除区域。
        surface = self._canvas_service()._attached(view_id).surface
        cb_ax1 = surface.figure.add_axes([0.85, 0.55, 0.08, 0.35])
        cb_ax1._arpes_band_target = ("region", id1)
        cb_ax2 = surface.figure.add_axes([0.85, 0.10, 0.08, 0.35])
        cb_ax2._arpes_band_target = ("region", id2)
        surface.canvas.draw()

        def _axes_center_viewport(axes_obj):
            bbox = axes_obj.get_window_extent()
            cx = float((bbox.x0 + bbox.x1) / 2.0)
            cy_mpl = float((bbox.y0 + bbox.y1) / 2.0)
            height = float(surface.figure.bbox.height)
            return (cx, height - cy_mpl)

        menu = self._open_menu(view_id, _axes_center_viewport(cb_ax1))
        actions = list(menu.actions())
        self.assertEqual(
            [action.text() for action in actions[:3]], ["复制色带", "粘贴色带", ""]
        )
        self.assertTrue(actions[0].isEnabled())
        self.assertFalse(actions[1].isEnabled())
        self.assertFalse(any(a.text().startswith("删除增强区域") for a in actions))
        actions[0].trigger()
        self.assertEqual(
            self.enh_runtime.color_band_clipboard["levels"], (11.0, 61.0, 91.0)
        )
        self._canvas_service().close_context_menu()

        # 下一次命中另一区域色带：粘贴可用且只改目标色带。
        menu2 = self._open_menu(view_id, _axes_center_viewport(cb_ax2))
        actions2 = list(menu2.actions())
        self.assertEqual(
            [action.text() for action in actions2[:3]], ["复制色带", "粘贴色带", ""]
        )
        self.assertTrue(actions2[1].isEnabled())
        actions2[1].trigger()
        updated = self._state(page.page_id)
        region2 = next(r for r in updated["regions"] if r["region_id"] == id2)
        region1 = next(r for r in updated["regions"] if r["region_id"] == id1)
        self.assertEqual(tuple(region2["style"]["levels"]), (11.0, 61.0, 91.0))
        self.assertEqual(tuple(region1["style"]["levels"]), (11.0, 61.0, 91.0))
        self._canvas_service().close_context_menu()

    # ------------------------------------------------------------------ G4-020 区域上限
    def test_region_limit_gives_notice_and_disables_add_entry(self):
        _workspace, _data, canvas = self.boot()
        page, receipt = self._make_page(
            "test.gap:map2d",
            {"slice_info": {"axis": 2, "index": 0}},
            title="上限页",
        )
        notices = []
        limit_events = []
        self.enh_ctx.subscribe(
            "builtin.local_enhancement.notice", lambda payload: notices.append(dict(payload))
        )
        self.enh_ctx.subscribe(
            "builtin.local_enhancement.region_limit_reached",
            lambda payload: limit_events.append(dict(payload)),
        )
        for index in range(state_module.MAX_REGIONS):
            region = self.enh_runtime.add_region()
            self.assertIsNotNone(region, f"第 {index + 1} 个区域应可创建")
        state = self.enh_runtime.card_state() or {}
        self.assertEqual(len(state["regions"]), state_module.MAX_REGIONS)
        self.assertTrue(state["at_limit"])
        self.assertEqual(state["max_regions"], state_module.MAX_REGIONS)

        add_action = self._menu_contribution(
            "builtin.local_enhancement:menu_add_region"
        ).action_factory(self.enh_ctx)
        self.assertEqual(add_action.text(), "添加局部增强区域")
        self.assertFalse(add_action.isEnabled())

        # 第 33 个：不静默返回 None，而是给出明确提示与事件。
        self.assertIsNone(self.enh_runtime.add_region())
        self.assertTrue(
            any("32" in str(item.get("message")) for item in notices), notices
        )
        self.assertEqual(len(limit_events), 1)
        self.assertEqual(limit_events[0]["max_regions"], state_module.MAX_REGIONS)
        self.assertEqual(len(self._state(page.page_id)["regions"]), state_module.MAX_REGIONS)

        tools = {
            tool.tool_id: tool
            for tool in self.enh_ctx.contributions(EXT_AGENT_TOOLS)
            if getattr(tool, "tool_id", "").startswith("builtin.local_enhancement:")
        }
        result = tools["builtin.local_enhancement:add_region"].handler({})
        self.assertFalse(result["ok"])
        self.assertEqual(result["code"], "limit_reached")
        self.assertIn("32", result["message"])
        self.assertEqual(len(self._state(page.page_id)["regions"]), state_module.MAX_REGIONS)

        # 删除一个后新增入口恢复可用。
        removed = self._state(page.page_id)["regions"][0]["region_id"]
        self.assertTrue(self.enh_runtime.delete_region(removed))
        refreshed = self.enh_runtime.card_state() or {}
        self.assertFalse(refreshed["at_limit"])
        enabled_action = self._menu_contribution(
            "builtin.local_enhancement:menu_add_region"
        ).action_factory(self.enh_ctx)
        self.assertTrue(enabled_action.isEnabled())
        self.assertIsNotNone(self.enh_runtime.add_region())
        self.assertEqual(len(self._state(page.page_id)["regions"]), state_module.MAX_REGIONS)
        del page, receipt, canvas


if __name__ == "__main__":
    unittest.main()
