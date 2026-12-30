# -*- coding: utf-8 -*-
"""Phase 6 flow 2: 3D home -> XY/XZ/YZ slices, view grid operations, toolbar and context menus."""
from __future__ import annotations

import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("MPLBACKEND", "Agg")

import numpy as np
from PyQt5.QtWidgets import QMenu

from bandscope.contracts.services import CORE_CANVAS, CORE_SHELL, CORE_WORKSPACE
from bandscope.core.local_enhancement import physical_bounds
from tests.integration._parity_flow_support import (
    boot_flow_runtime,
    ensure_app,
    load_source_via_command,
    page_view,
    process_events,
    show_window,
    synthetic_4d,
    wait_until,
    wait_view_snapshot,
)


def _top_texts(menu):
    return [action.text() for action in menu.actions()]


def _find_action(menu, predicate):
    for action in menu.actions():
        if predicate(action):
            return action
        submenu = action.menu()
        if submenu is not None:
            found = _find_action(submenu, predicate)
            if found is not None:
                return found
    return None


def _action_texts(menu):
    texts = []
    for action in menu.actions():
        if action.text():
            texts.append(action.text())
        if action.menu() is not None:
            texts.extend(_action_texts(action.menu()))
    return texts


class Flow2SlicesViewsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="bandscope-flow2-")
        self.tmp_root = Path(self._tmp.name)
        self.runtime = None

    def tearDown(self):
        if self.runtime is not None:
            try:
                self.runtime.shutdown()
            except Exception:
                pass
            self.runtime = None
        process_events(self.app, rounds=5)
        self._tmp.cleanup()

    def boot(self):
        runtime, receipt = boot_flow_runtime(self.tmp_root)
        self.runtime = runtime
        self.assertTrue(receipt.ok, receipt.to_dict())
        window = show_window(runtime)
        shell = runtime.services.lookup(CORE_SHELL)
        workspace = runtime.services.lookup(CORE_WORKSPACE)
        canvas = runtime.services.lookup(CORE_CANVAS)
        fixture = synthetic_4d(self.tmp_root / "flow2_4d.npz")
        source_id = load_source_via_command(runtime, fixture["path"], display_name="合成 4D")
        home = workspace.active_page()
        self.assertIsNotNone(home)
        self.assertIsNotNone(wait_view_snapshot(canvas, home.page_id, timeout=15.0, app=self.app)[0])
        process_events(self.app, rounds=3)
        return window, shell, workspace, canvas, fixture, source_id, home

    # ------------------------------------------------------------------ 2a
    def test_slices_via_toolbar_focus_tool_order_state_and_grid_ops(self):
        window, _shell, workspace, canvas, _fixture, source_id, home = self.boot()
        host = window.slot_host("canvas.floating_toolbar")
        self.assertIsNotNone(host)
        overlay = window.floating_toolbar_overlay
        home_view = page_view(workspace, home.page_id)
        self.assertIsNotNone(home_view)

        # toolbar order and 1.x geometry on the 3D volume state
        ordered = [item[0] for item in host.ordered_items()]
        anchors_expected = [
            "anchor:tool.crop",
            "anchor:tool.selection",
            "builtin.slicing:slice_xy",
            "builtin.slicing:slice_xz",
            "builtin.slicing:slice_yz",
            "anchor:tool.rotation",
            "builtin.export:floating_export",
            "anchor:tool.reset",
            "anchor:tool.axes",
            "anchor:tool.flip",
            "anchor:tool.focus",
        ]
        self.assertNotIn("builtin.display_controls:preset_3d", ordered)
        positions = [ordered.index(item) for item in anchors_expected if item in ordered]
        self.assertEqual(positions, sorted(positions), ordered)
        self.assertTrue(host.entry_visible("builtin.slicing:slice_xy"))
        self.assertTrue(host.entry_visible("builtin.slicing:slice_xz"))
        self.assertTrue(host.entry_visible("builtin.slicing:slice_yz"))
        self.assertFalse(host.entry_visible("builtin.slicing:return_3d"))
        self.assertFalse(host.entry_visible("anchor:tool.focus"))
        for item_id in ("anchor:tool.axes", "builtin.export:floating_export"):
            tool = host.widgets_for_item(item_id)[0]
            self.assertEqual(tool.property("buttonKind"), "quiet")
            self.assertIn("border-radius", tool.styleSheet())
        separators = tuple(host._toolbar_separators)
        with mock.patch.object(host, "_layout_floating_toolbar", wraps=host._layout_floating_toolbar) as layout:
            host.refresh()
            host.refresh()
            layout.assert_not_called()
        self.assertEqual(tuple(host._toolbar_separators), separators)
        slice_widgets = {}
        for plane in ("xy", "xz", "yz"):
            widget = host.widgets_for_item(f"builtin.slicing:slice_{plane}")[0]
            slice_widgets[plane] = widget
            self.assertEqual(widget.text(), plane.upper())
            self.assertEqual((widget.width(), widget.height()), (28, 26))
            self.assertEqual(widget.objectName(), f"slicing_slice_{plane}_button")
            self.assertIn("切片", widget.toolTip())
        for item_id in ("anchor:tool.crop", "anchor:tool.selection", "anchor:tool.reset",
                        "anchor:tool.axes", "anchor:tool.flip"):
            widget = host.widgets_for_item(item_id)[0]
            self.assertFalse(widget.icon().isNull(), item_id)
        self.assertEqual(slice_widgets["xy"].accessibleName(), "XY")
        self.assertTrue(overlay._should_show)
        self.assertEqual(overlay.active_view_id, home_view.view_id)

        # create XY/XZ/YZ one at a time through the real toolbar buttons + return-to-3D
        created = {}
        for plane, axis_index in (("xy", 2), ("xz", 1), ("yz", 0)):
            self.assertTrue(
                wait_until(
                    lambda p=plane: host.entry_enabled(f"builtin.slicing:slice_{p}"),
                    timeout=8.0,
                    app=self.app,
                )
            )
            button = host.widgets_for_item(f"builtin.slicing:slice_{plane}")[0]
            button.click()
            self.assertTrue(
                wait_until(
                    lambda: workspace.active_page() is not None
                    and workspace.active_page().page_kind == "builtin:axis_integral",
                    timeout=10.0,
                    app=self.app,
                )
            )
            slice_page = workspace.active_page()
            params = slice_page.provenance["params"]
            self.assertEqual(int(params["axis_index"]), axis_index)
            self.assertEqual(params["plane"], plane)
            created[plane] = slice_page
            self.assertIsNotNone(
                wait_view_snapshot(canvas, slice_page.page_id, timeout=10.0, app=self.app)[0]
            )
            # 2D slice state: presets hidden, return-3D absent, focus button visible
            self.assertTrue(
                wait_until(
                    lambda: not host.entry_visible("builtin.slicing:return_3d")
                    and not host.entry_visible("builtin.slicing:slice_xy"),
                    timeout=8.0,
                    app=self.app,
                )
            )
            self.assertFalse(host.entry_visible("builtin.display_controls:preset_3d"))
            self.assertFalse(host.entry_enabled("anchor:tool.reset"))
            self.assertFalse(host.widgets_for_item("builtin.slicing:return_3d"))
            self.assertTrue(workspace.activate_page(home.page_id).ok)
            self.assertTrue(
                wait_until(
                    lambda: workspace.active_page() is not None
                    and workspace.active_page().page_id == home.page_id,
                    timeout=8.0,
                    app=self.app,
                )
            )
            self.assertTrue(host.entry_visible("builtin.slicing:slice_xy"))
        self.assertEqual(len(workspace.list_views()), 4)
        self.assertEqual(len(list(workspace.list_pages(source_id))), 4)
        for plane, page in created.items():
            self.assertEqual(workspace.get_page(page.page_id).page_kind, "builtin:axis_integral")
            self.assertEqual(workspace.resolve_return_3d_page(page.page_id), home.page_id)
            self.assertIsNotNone(page_view(workspace, page.page_id))

        # focus switching updates overlay
        slice_xy = created["xy"]
        xy_view = page_view(workspace, slice_xy.page_id).view_id
        self.assertTrue(workspace.activate_view(xy_view).ok)
        process_events(self.app, rounds=3)
        self.assertEqual(workspace.active_view().view_id, xy_view)
        self.assertEqual(overlay.active_view_id, xy_view)
        self.assertTrue(workspace.activate_page(home.page_id).ok)
        process_events(self.app, rounds=3)
        self.assertEqual(workspace.active_page().page_id, home.page_id)

        # drag-in: open an empty slot and bind a page by drop / attach
        empty = workspace.open_empty_view(activate=True)
        self.assertTrue(empty.ok, empty.message)
        dropped = workspace.attach_page_to_view(empty.view_id, slice_xy.page_id, activate=True)
        self.assertTrue(dropped.ok, dropped.message)
        self.assertEqual(workspace.get_page(slice_xy.page_id).page_id, slice_xy.page_id)
        self.assertIsNotNone(page_view(workspace, slice_xy.page_id))
        self.assertEqual(workspace.active_view().view_id, page_view(workspace, slice_xy.page_id).view_id)

        # swap two views: pages exchange slots
        views = list(workspace.list_views())
        view_a, view_b = views[0], views[1]
        page_a, page_b = view_a.page_id, view_b.page_id
        swapped = workspace.swap_views(view_a.view_id, view_b.view_id)
        self.assertTrue(swapped.ok, swapped.message)
        after = list(workspace.list_views())
        self.assertEqual(
            [view.view_id for view in after[:2]], [view_b.view_id, view_a.view_id]
        )
        by_id = {view.view_id: view for view in after}
        self.assertEqual(by_id[view_a.view_id].page_id, page_a)
        self.assertEqual(by_id[view_b.view_id].page_id, page_b)

        # zoom: only enabled with >= 2 views; one zoomed target follows focus; closing back to one exits
        focus_widget = host.widgets_for_item("anchor:tool.focus")[0]
        self.assertTrue(host.entry_enabled("anchor:tool.focus"))
        self.assertTrue(workspace.set_view_zoomed(view_a.view_id, True).ok)
        self.assertTrue(workspace.set_view_zoomed(view_b.view_id, True).ok)
        zoomed = [view.view_id for view in workspace.list_views() if view.is_zoomed]
        self.assertEqual(zoomed, [view_b.view_id])
        self.assertTrue(workspace.set_view_zoomed(view_b.view_id, False).ok)
        self.assertFalse(any(view.is_zoomed for view in workspace.list_views()))
        self.assertTrue(workspace.set_view_zoomed(view_a.view_id, True).ok)
        self.assertTrue(workspace.activate_view(view_b.view_id).ok)
        process_events(self.app, rounds=3)
        self.assertTrue(focus_widget.isChecked())
        self.assertTrue(workspace.activate_view(view_a.view_id).ok)
        process_events(self.app, rounds=3)
        self.assertTrue(focus_widget.isChecked())
        # close views down to a single one; zoom must exit and focus button hides
        keep = None
        for view in list(workspace.list_views()):
            if view.view_id == view_a.view_id:
                keep = view
                continue
            self.assertTrue(workspace.close_view(view.view_id).ok)
            process_events(self.app, rounds=2)
        self.assertEqual(len(workspace.list_views()), 1)
        self.assertIsNotNone(keep)
        remaining = workspace.list_views()[0]
        self.assertFalse(remaining.is_zoomed)
        self.assertTrue(
            wait_until(lambda: not host.entry_visible("anchor:tool.focus"), timeout=8.0, app=self.app)
        )
        self.assertTrue(overlay._should_show)

        # close and reopen: page survives and re-renders
        closed_page = workspace.get_page(remaining.page_id)
        self.assertTrue(workspace.close_view(remaining.view_id).ok)
        process_events(self.app, rounds=2)
        self.assertEqual(len(workspace.list_views()), 0)
        self.assertIsNotNone(workspace.get_page(closed_page.page_id))
        reopened = workspace.open_page_in_new_view(closed_page.page_id, activate=True)
        self.assertTrue(reopened.ok, reopened.message)
        self.assertTrue(reopened.view_opened)
        self.assertIsNotNone(
            wait_view_snapshot(canvas, closed_page.page_id, timeout=10.0, app=self.app)[0]
        )

    # ------------------------------------------------------------------ 2b
    def test_analysis_toolbar_uses_current_focus_and_cancel_leaves_workspace_intact(self):
        window, _shell, workspace, canvas, _fixture, _sid, home = self.boot()
        host = window.slot_host("canvas.floating_toolbar")
        analysis = self.runtime.active_instance("builtin.spectral_analysis").plugin.runtime
        slicing = self.runtime.active_instance("builtin.slicing").plugin.runtime
        derivative = "builtin.spectral_analysis:second_derivative"
        log = "builtin.spectral_analysis:log_curve"

        def check_tools(visible):
            process_events(self.app, rounds=4)
            for key in (derivative, log):
                self.assertEqual(host.entry_visible(key), visible == key)
            if visible:
                return host.widgets_for_item(visible)[0]

        before = len(workspace.list_pages())
        with mock.patch.object(analysis, "_ask_derivative_axis", return_value=None) as choose:
            check_tools(derivative).click()
            choose.assert_called_once()
            self.assertEqual(len(workspace.list_pages()), before)
            self.assertEqual(workspace.active_page().page_id, home.page_id)
            xz = slicing.create_axis_slice((1,), source_page=home)[0]
            wait_view_snapshot(canvas, xz.page_id, app=self.app)
            check_tools(derivative).click()
            choose.assert_called_once()
        result = workspace.active_page()
        self.assertEqual(result.page_kind, "builtin:second_derivative")
        self.assertEqual(result.parent_page_id, xz.page_id)
        self.assertEqual(result.provenance["params"]["derivative_axis"], "E")
        check_tools(None)
        dos = analysis.create_energy_dos(home.page_id)
        self.assertTrue(dos.ok, dos.message)
        self.assertEqual(workspace.active_page().page_id, dos.page_id)
        check_tools(log)
        self.assertTrue(workspace.activate_view(page_view(workspace, xz.page_id).view_id).ok)
        check_tools(derivative)
        self.assertTrue(workspace.activate_view(page_view(workspace, dos.page_id).view_id).ok)
        check_tools(log).click()
        result = workspace.active_page()
        self.assertEqual(result.page_kind, "builtin:log_curve")
        self.assertEqual(result.parent_page_id, dos.page_id)
        check_tools(None)
        empty = workspace.open_empty_view(activate=True)
        self.assertTrue(empty.ok, empty.message)
        check_tools(None)
        self.assertTrue(workspace.activate_view(page_view(workspace, xz.page_id).view_id).ok)
        with mock.patch.object(workspace, "_view_admission", return_value=False), mock.patch.object(
            workspace, "_show_message"
        ) as notice:
            check_tools(derivative).click()
        self.assertEqual(len(workspace.list_views()), 6)
        self.assertEqual(workspace.active_page().page_id, xz.page_id)
        self.assertIn("内存不足", notice.call_args[0][1])
        siblings = [p for p in workspace.list_pages()
                    if p.parent_page_id == xz.page_id and p.page_kind == "builtin:second_derivative"]
        self.assertEqual(len(siblings), 2)

    def test_context_menu_targets_non_focused_view_and_deleted_target(self):
        window, _shell, workspace, canvas, _fixture, _source_id, home = self.boot()
        home_view = page_view(workspace, home.page_id)
        # create a 2D XY slice (needs X/Y) and a 1D energy DOS result page
        slicing = self.runtime.active_instance("builtin.slicing").plugin.runtime
        receipts = slicing.slice_three_directions()
        self.assertEqual(len(receipts), 3)
        xy_receipt = receipts[0]
        xy_page = workspace.get_page(xy_receipt.page_id)
        xy_view = page_view(workspace, xy_page.page_id).view_id
        wait_view_snapshot(canvas, xy_page.page_id, app=self.app)
        spectral = self.runtime.active_instance("builtin.spectral_analysis").plugin.runtime
        dos_receipt = spectral.create_energy_dos(home.page_id, open_view=True, activate=False)
        self.assertTrue(dos_receipt.ok, dos_receipt.message)
        dos_view = page_view(workspace, dos_receipt.page_id).view_id
        # 1D 渲染面不保留 DataSnapshot，曲线绘制完成后才提供视口坐标映射。
        self.assertTrue(
            wait_until(
                lambda: canvas.map_2d_data_to_viewport(dos_view, 0.0, 0.0) is not None,
                app=self.app,
            )
        )

        # focus the 3D home view; right-click the non-focused 1D DOS view
        self.assertTrue(workspace.activate_view(home_view.view_id).ok)
        process_events(self.app, rounds=3)
        self.assertEqual(workspace.active_view().view_id, home_view.view_id)
        menu_dos = canvas.open_context_menu(dos_view, None, (10.0, 10.0), execute=False)
        self.assertIsNotNone(menu_dos)
        try:
            payload = canvas.context_menu_context()
            self.assertEqual(payload["view_id"], dos_view)
            self.assertEqual(payload["page_id"], dos_receipt.page_id)
            # 上下文载荷携带命中对象（非焦点视图也按命中视图/页面装配）
            self.assertEqual(payload["hit_object"]["view_id"], dos_view)
            self.assertEqual(payload["hit_object"]["page_id"], dos_receipt.page_id)
            self.assertEqual(canvas.context_menu_hit()["view_id"], dos_view)
            texts = _action_texts(menu_dos)
            self.assertNotIn("处理分析", texts)
            self.assertNotIn("轴标题", _top_texts(menu_dos))
            # 非焦点 1D 视图按命中页提供曲线操作，命令也作用于命中页
            self.assertIn("复制", texts)
            self.assertNotIn("取对数 (log10)", texts)
            copy_nonfocus = next(a for a in menu_dos.actions() if a.text() == "复制")
            self.assertTrue(copy_nonfocus.isEnabled())
            copy_nonfocus.trigger()
            dos_curve = workspace.get_page(dos_receipt.page_id).provenance["params"]["base_curve"]
            self.assertIsNotNone(spectral.curve_clipboard)
            np.testing.assert_allclose(
                spectral.curve_clipboard["y_data"], dos_curve["y_data"], atol=1e-9
            )
        finally:
            canvas.close_context_menu()
            menu_dos.deleteLater()

        # focused 1D result page exposes curve operations in its context menu
        self.assertTrue(workspace.activate_page(dos_receipt.page_id).ok)
        process_events(self.app, rounds=3)
        menu_dos_focus = canvas.open_context_menu(dos_view, None, (10.0, 10.0), execute=False)
        try:
            texts_focus = _action_texts(menu_dos_focus)
            self.assertTrue(
                any(text in ("复制", "粘贴", "取对数 (log10)") for text in texts_focus),
                texts_focus,
            )
        finally:
            canvas.close_context_menu()
            menu_dos_focus.deleteLater()
        self.assertTrue(workspace.activate_page(home.page_id).ok)
        process_events(self.app, rounds=3)

        # right-click 3D home (focused) -> analysis submenu + flat 1.x axis title items
        menu_home = canvas.open_context_menu(home_view.view_id, None, (10.0, 10.0), execute=False)
        self.assertIsNotNone(menu_home)
        try:
            top = _top_texts(menu_home)
            self.assertIn("处理分析", top)
            self.assertNotIn("轴标题", top)
            self.assertIn("轴标题…", top)
            self.assertIn("恢复默认文字", top)
            analysis = next(a for a in menu_home.actions() if a.text() == "处理分析")
            self.assertIsInstance(analysis.menu(), QMenu)
            self.assertEqual([a.text() for a in analysis.menu().actions()], ["能级态密度"])
            reset_3d = next(a for a in menu_home.actions() if a.text() == "恢复默认文字")
            self.assertFalse(reset_3d.isEnabled())
            # colour band entries absent on a blank 3D hit without enhancement regions
            self.assertNotIn("复制色带", top)
            # right-click a different non-focused 2D slice view: menu reflects that 2D page
            menu_slice = canvas.open_context_menu(xy_view, None, (10.0, 10.0), execute=False)
            self.assertIsNotNone(menu_slice)
            try:
                self.assertEqual(canvas.context_menu_context()["view_id"], xy_view)
                slice_top = [t for t in _top_texts(menu_slice) if t]
                for label in ("横轴标题…", "纵轴标题…", "恢复默认文字", "恢复默认位置"):
                    self.assertIn(label, slice_top)
                self.assertEqual(
                    canvas.context_menu_view_id, xy_view
                )
            finally:
                canvas.close_context_menu()
                menu_slice.deleteLater()
        finally:
            menu_home.deleteLater()

        # axis title override + reset action updates only the right-clicked view's page
        canvas.apply_three_d_axis_title_texts({"X": "Kx Custom"}, page_id=home.page_id)
        menu_title = canvas.open_context_menu(home_view.view_id, None, (10.0, 10.0), execute=False)
        try:
            reset = _find_action(menu_title, lambda a: a.text() == "恢复默认文字")
            self.assertIsNotNone(reset)
            self.assertTrue(reset.isEnabled())
            reset.trigger()
        finally:
            canvas.close_context_menu()
            menu_title.deleteLater()
        self.assertTrue(
            canvas.three_d_axis_title_overrides(page_id=home.page_id) == {}
        )

        # enhancement region / colour band hit on the non-focused 2D slice view
        enh = self.runtime.active_instance("builtin.local_enhancement").plugin.runtime
        self.assertTrue(workspace.activate_page(xy_page.page_id).ok)
        process_events(self.app, rounds=3)
        region = enh.add_region()
        self.assertIsNotNone(region)
        region_id = region["region_id"]
        # switch focus back to home, keep the slice view non-focused
        self.assertTrue(workspace.activate_view(home_view.view_id).ok)
        process_events(self.app, rounds=3)
        self.assertEqual(workspace.active_view().view_id, home_view.view_id)
        context = enh.context_for(xy_page)
        self.assertIsNotNone(context)
        bounds = physical_bounds(context, region["bounds"])
        center = ((bounds[0] + bounds[1]) / 2.0, (bounds[2] + bounds[3]) / 2.0)
        viewport = canvas.map_2d_data_to_viewport(xy_view, *center)
        self.assertIsNotNone(viewport)
        menu_region = canvas.open_context_menu(xy_view, None, viewport, execute=False)
        self.assertIsNotNone(menu_region)
        try:
            texts = _action_texts(menu_region)
            # 1.x 对齐：点击区域内部仅出现删除/添加/显示全部，不出现色带复制/粘贴。
            self.assertNotIn("复制色带", texts)
            self.assertNotIn("粘贴色带", texts)
            self.assertTrue(any(text.startswith("删除增强区域") for text in texts), texts)
            self.assertIn("添加局部增强区域", texts)
            self.assertIn("显示全部增强区域", texts)
            delete_action = _find_action(
                menu_region, lambda a: a.text().startswith("删除增强区域")
            )
            self.assertIsNotNone(delete_action)
        finally:
            canvas.close_context_menu()
            menu_region.deleteLater()

        # 挂载 2D 色带轴（区域色带与背景色带），验证非焦点/焦点色带复制与粘贴。
        xy_surface = canvas._attached(xy_view).surface
        cb_region = xy_surface.figure.add_axes([0.85, 0.55, 0.08, 0.35])
        cb_region._arpes_band_target = ("region", region_id)
        cb_bg = xy_surface.figure.add_axes([0.85, 0.10, 0.08, 0.35])
        cb_bg._arpes_band_target = ("background", None)
        xy_surface.canvas.draw()

        def _cb_viewport(axes_obj):
            bbox = axes_obj.get_window_extent()
            cx = float((bbox.x0 + bbox.x1) / 2.0)
            cy_mpl = float((bbox.y0 + bbox.y1) / 2.0)
            height = float(xy_surface.figure.bbox.height)
            return (cx, height - cy_mpl)

        region_cb_vp = _cb_viewport(cb_region)
        bg_cb_vp = _cb_viewport(cb_bg)
        menu_cb_nf = canvas.open_context_menu(xy_view, None, region_cb_vp, execute=False)
        self.assertIsNotNone(menu_cb_nf)
        try:
            top = _top_texts(menu_cb_nf)
            self.assertEqual(top[:3], ["复制色带", "粘贴色带", ""])
            copy_action = next(a for a in menu_cb_nf.actions() if a.text() == "复制色带")
            self.assertTrue(copy_action.isEnabled())
            # 非焦点区域色带「复制色带」必须把被右键页面的色带写入剪贴板
            region_levels = tuple(
                float(v)
                for v in workspace.get_page(xy_page.page_id)
                .provenance["params"]["local_enhancement"]["regions"][0]["style"]["levels"]
            )
            copy_action.trigger()
            self.assertIsNotNone(enh.color_band_clipboard)
            self.assertEqual(tuple(enh.color_band_clipboard["levels"]), region_levels)
        finally:
            canvas.close_context_menu()
            menu_cb_nf.deleteLater()

        # background colour band target (hitting background colorbar): copy/paste, no delete
        self.assertTrue(workspace.activate_page(xy_page.page_id).ok)
        process_events(self.app, rounds=2)
        import copy as _copy
        state = _copy.deepcopy(
            workspace.get_page(xy_page.page_id).provenance["params"]["local_enhancement"]
        )
        state["regions"][0]["style"]["levels"] = (11.0, 61.0, 91.0)
        updated_state = workspace.update_page_params(
            xy_page.page_id, {"local_enhancement": state}, recompute=False
        )
        self.assertTrue(updated_state.ok, updated_state.message)
        process_events(self.app, rounds=2)
        # focused region colorbar hit: copy works; paste onto background colorbar transfers the band style
        menu_region_focus = canvas.open_context_menu(xy_view, None, region_cb_vp, execute=False)
        self.assertIsNotNone(menu_region_focus)
        try:
            copy_focus = next(
                a for a in menu_region_focus.actions() if a.text() == "复制色带"
            )
            self.assertTrue(copy_focus.isEnabled())
            copy_focus.trigger()
        finally:
            canvas.close_context_menu()
            menu_region_focus.deleteLater()
        self.assertIsNotNone(enh.color_band_clipboard)
        self.assertEqual(tuple(enh.color_band_clipboard["levels"]), (11.0, 61.0, 91.0))
        menu_bg = canvas.open_context_menu(xy_view, None, bg_cb_vp, execute=False)
        self.assertIsNotNone(menu_bg)
        try:
            top_bg = _top_texts(menu_bg)
            self.assertEqual(top_bg[:3], ["复制色带", "粘贴色带", ""])
            texts_bg = _action_texts(menu_bg)
            self.assertFalse(any(text.startswith("删除增强区域") for text in texts_bg), texts_bg)
            self.assertIn("添加局部增强区域", texts_bg)
            paste_bg = next(a for a in menu_bg.actions() if a.text() == "粘贴色带")
            self.assertTrue(paste_bg.isEnabled())
            paste_bg.trigger()
        finally:
            canvas.close_context_menu()
            menu_bg.deleteLater()
        pasted_state = workspace.get_page(xy_page.page_id).provenance["params"]["local_enhancement"]
        self.assertEqual(tuple(pasted_state["background"]["levels"]), (11.0, 61.0, 91.0))
        # non-focused paste targets the right-clicked slice page, not the focused page
        reset_state = _copy.deepcopy(pasted_state)
        reset_state["background"]["levels"] = (1.0, 2.0, 3.0)
        reset = workspace.update_page_params(
            xy_page.page_id, {"local_enhancement": reset_state}, recompute=False
        )
        self.assertTrue(reset.ok, reset.message)
        process_events(self.app, rounds=2)
        self.assertTrue(workspace.activate_view(home_view.view_id).ok)
        process_events(self.app, rounds=3)
        home_state_before_paste = _copy.deepcopy(
            workspace.get_page(home.page_id).provenance["params"].get("local_enhancement")
        )
        menu_paste_nf = canvas.open_context_menu(xy_view, None, bg_cb_vp, execute=False)
        self.assertIsNotNone(menu_paste_nf)
        try:
            paste_nf = next(a for a in menu_paste_nf.actions() if a.text() == "粘贴色带")
            self.assertTrue(paste_nf.isEnabled())
            paste_nf.trigger()
        finally:
            canvas.close_context_menu()
            menu_paste_nf.deleteLater()
        pasted_nf = workspace.get_page(xy_page.page_id).provenance["params"]["local_enhancement"]
        self.assertEqual(tuple(pasted_nf["background"]["levels"]), (11.0, 61.0, 91.0))
        self.assertEqual(
            workspace.get_page(home.page_id).provenance["params"].get("local_enhancement"),
            home_state_before_paste,
        )
        # hit outside the display domain: no colour-band actions at all
        menu_far = canvas.open_context_menu(xy_view, None, (-5000.0, -5000.0), execute=False)
        try:
            texts_far = _action_texts(menu_far)
            self.assertNotIn("复制色带", texts_far)
            self.assertNotIn("粘贴色带", texts_far)
        finally:
            canvas.close_context_menu()
            menu_far.deleteLater()

        # delete the right-clicked target page before the command fires: must not touch the focused page
        self.assertTrue(workspace.activate_view(home_view.view_id).ok)
        process_events(self.app, rounds=2)
        home_region = enh.add_region()
        self.assertIsNotNone(home_region)
        home_state_before = workspace.get_page(home.page_id).provenance["params"].get(
            "local_enhancement"
        )
        self.assertTrue(workspace.activate_page(xy_page.page_id).ok)
        process_events(self.app, rounds=2)
        menu_stale = canvas.open_context_menu(xy_view, None, viewport, execute=False)
        self.assertIsNotNone(menu_stale)
        delete_stale = _find_action(menu_stale, lambda a: a.text().startswith("删除增强区域"))
        self.assertIsNotNone(delete_stale)
        self.assertTrue(workspace.delete_page(xy_page.page_id).ok)
        delete_stale.trigger()
        canvas.close_context_menu()
        menu_stale.deleteLater()
        process_events(self.app, rounds=3)
        self.assertEqual(
            workspace.get_page(home.page_id).provenance["params"].get("local_enhancement"),
            home_state_before,
        )
        self.assertIsNotNone(workspace.get_page(home.page_id))

    # ------------------------------------------------------------------ 2b-2
    def test_context_menu_analysis_and_enhancement_actions_target_hit_page(self):
        window, _shell, workspace, canvas, _fixture, _source_id, home = self.boot()
        home_view = page_view(workspace, home.page_id).view_id
        slicing = self.runtime.active_instance("builtin.slicing").plugin.runtime
        receipts = slicing.slice_three_directions()
        self.assertEqual(len(receipts), 3)
        # slice_three_directions creates XY/XZ/YZ; last (YZ, axis_index 0) is focused
        yz_receipt = receipts[2]
        yz_page = workspace.get_page(yz_receipt.page_id)
        yz_view = page_view(workspace, yz_page.page_id).view_id
        self.assertIsNotNone(yz_view)
        wait_view_snapshot(canvas, yz_page.page_id, app=self.app)
        self.assertTrue(workspace.activate_view(home_view).ok)
        process_events(self.app, rounds=3)
        self.assertEqual(workspace.active_view().view_id, home_view)

        # analysis submenu action on a non-focused 2D view creates from the hit page
        menu = canvas.open_context_menu(yz_view, None, (10.0, 10.0), execute=False)
        self.assertIsNotNone(menu)
        try:
            payload = canvas.context_menu_context()
            self.assertEqual(payload["view_id"], yz_view)
            self.assertEqual(payload["page_id"], yz_page.page_id)
            self.assertEqual(payload["hit_object"]["page_id"], yz_page.page_id)
            analysis = next(a for a in menu.actions() if a.text() == "处理分析")
            self.assertIsInstance(analysis.menu(), QMenu)
            dos_action = next(a for a in analysis.menu().actions() if a.text() == "能级态密度")
            self.assertTrue(dos_action.isEnabled())
            dos_action.trigger()
        finally:
            canvas.close_context_menu()
            menu.deleteLater()
        process_events(self.app, rounds=3)
        created = [
            page for page in workspace.list_pages()
            if str(getattr(page, "page_kind", "")) == "builtin:energy_dos"
        ]
        self.assertEqual(len(created), 1)
        created_params = created[0].provenance["params"]
        self.assertEqual(str(created_params.get("source_page_id")), yz_page.page_id)
        self.assertNotEqual(str(created_params.get("source_page_id")), home.page_id)

        # close the result view, refocus home and verify enhancement add targets the hit page
        for view in workspace.list_views():
            if str(getattr(view, "page_id", "")) == str(created[0].page_id):
                self.assertTrue(workspace.close_view(view.view_id).ok)
        self.assertTrue(workspace.activate_view(home_view).ok)
        process_events(self.app, rounds=3)
        menu_enh = canvas.open_context_menu(yz_view, None, (10.0, 10.0), execute=False)
        self.assertIsNotNone(menu_enh)
        try:
            add_action = next(a for a in menu_enh.actions() if a.text() == "添加局部增强区域")
            self.assertTrue(add_action.isEnabled())
            add_action.trigger()
        finally:
            canvas.close_context_menu()
            menu_enh.deleteLater()
        process_events(self.app, rounds=2)
        yz_params = workspace.get_page(yz_page.page_id).provenance["params"]
        self.assertIsNotNone(yz_params.get("local_enhancement"))
        self.assertEqual(len(yz_params["local_enhancement"]["regions"]), 1)
        self.assertIsNone(
            workspace.get_page(home.page_id).provenance["params"].get("local_enhancement")
        )

    # ------------------------------------------------------------------ 2c
    def test_growth_beyond_six_cells_and_resource_denial(self):
        window, _shell, workspace, canvas, _fixture, source_id, home = self.boot()
        host = window.slot_host("canvas.floating_toolbar")
        self.assertEqual(len(workspace.list_views()), 1)
        self.assertFalse(host.entry_visible("anchor:tool.focus"))
        self.assertTrue(host.entry_visible("builtin.slicing:slice_xy"))

        # side-by-side: second page opens a second view; focus tool appears
        second = workspace.create_page(
            "builtin:home", source_id=source_id, params={"frame_index": 1},
            title="第二视图", open_view=True, activate=True,
        )
        self.assertTrue(second.ok, second.message)
        self.assertEqual(len(workspace.list_views()), 2)
        self.assertTrue(
            wait_until(lambda: host.entry_visible("anchor:tool.focus"), timeout=8.0, app=self.app)
        )
        self.assertTrue(host.entry_enabled("anchor:tool.focus"))
        self.assertTrue(window.floating_toolbar_overlay._should_show)

        # Keep the original bindings and verify all nine first frames.
        initial_views = [(v.view_id, v.page_id) for v in workspace.list_views()]
        for index in range(7):
            receipt = workspace.create_page(
                "builtin:home", source_id=source_id, params={"frame_index": index % 4},
                title=f"视图{len(workspace.list_views()) + 1}", open_view=True, activate=True,
            )
            self.assertTrue(receipt.ok, receipt.message)
            self.assertTrue(receipt.view_opened)
            process_events(self.app, rounds=2)
        views = tuple(workspace.list_views())
        self.assertEqual(len(views), 9)
        self.assertEqual(initial_views, [(v.view_id, v.page_id) for v in views[:2]])
        self.assertEqual(set(canvas.attached_views()), {v.view_id for v in views})
        for view in views:
            snapshot, _, actual = wait_view_snapshot(canvas, view.page_id, app=self.app)
            self.assertIsNotNone(snapshot)
            self.assertEqual(actual, view.view_id)
        self.assertTrue(workspace.health_check())
        pages_before = len(list(workspace.list_pages(source_id)))

        # Simulated pressure, independent of the current number of cells.
        with mock.patch.object(workspace, "_view_admission", return_value=False), mock.patch.object(
            workspace, "_show_message"
        ) as show:
            rejected = workspace.create_page(
                "builtin:home", source_id=source_id, params={"frame_index": 0},
                title="暂缓挂载", open_view=True, activate=True,
            )
        self.assertFalse(rejected.ok)
        self.assertEqual(rejected.code, "view_limit")
        self.assertTrue(rejected.page_registered)
        self.assertIsNotNone(workspace.get_page(rejected.page_id))
        self.assertEqual(tuple(workspace.list_views()), views)
        self.assertEqual(len(list(workspace.list_pages(source_id))), pages_before + 1)
        self.assertTrue(show.called)
        self.assertIn("内存不足", show.call_args[0][1])
        notice = workspace.last_limit_notice()
        self.assertEqual(notice["page_id"], rejected.page_id)
        self.assertEqual(notice["title"], show.call_args[0][0])

        with mock.patch.object(workspace, "_view_admission", return_value=False), mock.patch.object(
            workspace, "_show_message"
        ) as show2:
            opened = workspace.open_page_in_new_view(rejected.page_id, activate=True)
        self.assertFalse(opened.ok)
        self.assertEqual(opened.code, "view_limit")
        self.assertEqual(tuple(workspace.list_views()), views)
        self.assertTrue(show2.called)
        retry = workspace.open_page_in_new_view(rejected.page_id, activate=True)
        self.assertTrue(retry.ok, retry.message)
        self.assertEqual(len(workspace.list_views()), 10)
        self.assertIn(retry.view_id, canvas.attached_views())
        self.assertIsNotNone(wait_view_snapshot(canvas, rejected.page_id, app=self.app)[0])

        # single cell again -> focus tool hidden
        for view in list(workspace.list_views())[1:]:
            workspace.close_view(view.view_id)
        process_events(self.app, rounds=2)
        # keep only the original home view bound
        remaining = list(workspace.list_views())
        self.assertEqual(len(remaining), 1)
        self.assertTrue(
            wait_until(lambda: not host.entry_visible("anchor:tool.focus"), timeout=8.0, app=self.app)
        )
        self.assertTrue(remaining[0].page_id)

    def test_first_frame_failure_preserves_existing_canvas_and_retryable_page(self):
        _window, _shell, workspace, canvas, _fixture, source_id, home = self.boot()
        views = tuple(workspace.list_views())
        attached = tuple(canvas.attached_views())
        with mock.patch.object(canvas, "_render_builtin_model", return_value=False):
            receipt = workspace.create_page(
                "builtin:home", source_id=source_id, open_view=True, activate=True,
            )
        self.assertFalse(receipt.ok)
        self.assertEqual(receipt.code, "surface_unavailable")
        self.assertIn("首帧", receipt.message)
        self.assertTrue(receipt.page_registered)
        self.assertFalse(receipt.view_opened)
        self.assertIsNone(receipt.view_id)
        self.assertEqual(tuple(workspace.list_views()), views)
        self.assertEqual(tuple(canvas.attached_views()), attached)
        self.assertEqual(workspace.active_page().page_id, home.page_id)
        render = canvas._render_builtin_model

        def selective_failure(target, **kwargs):
            if target.page.page_id == receipt.page_id:
                return False
            return render(target, **kwargs)

        with mock.patch.object(canvas, "_render_builtin_model", side_effect=selective_failure):
            failed = workspace.activate_page(receipt.page_id)
        self.assertFalse(failed.ok)
        self.assertEqual(failed.code, "surface_unavailable")
        self.assertEqual(tuple(workspace.list_views()), views)
        self.assertEqual(tuple(canvas.attached_views()), attached)
        self.assertEqual(workspace.active_page().page_id, home.page_id)
        self.assertIsNotNone(wait_view_snapshot(canvas, home.page_id, app=self.app)[0])
        retry = workspace.open_page_in_new_view(receipt.page_id, activate=False)
        self.assertTrue(retry.ok, retry.message)
        self.assertIsNotNone(wait_view_snapshot(canvas, receipt.page_id, app=self.app)[0])
        self.assertEqual(workspace.active_page().page_id, home.page_id)

    # ------------------------------------------------------------------ 2d
    def test_home_single_layer_slice_pages_use_2d_surface_and_crops_stay_3d(self):
        window, _shell, workspace, canvas, fixture, source_id, home = self.boot()
        from bandscope.builtin.canvas.surfaces import BuiltinSurface2D, BuiltinSurface3D
        from bandscope.builtin.export.blender_batch import list_blender_pages
        from bandscope.contracts.services import EXT_PAGE_TYPES

        provider = next(
            item for item in self.runtime.extensions.contributions(EXT_PAGE_TYPES)
            if getattr(item, "page_kind", "") == "builtin:home"
        )
        host = window.slot_host("canvas.floating_toolbar")
        export_ctx = self.runtime.active_instance("builtin.export").context
        base = np.asarray(fixture["data"], dtype=np.float32)[..., 0]
        kx, ky, energy = fixture["kx"], fixture["ky"], fixture["E"]

        def open_page(params, title):
            receipt = workspace.create_page(
                "builtin:home", source_id=source_id, params=params,
                title=title, open_view=True, activate=True,
            )
            self.assertTrue(receipt.ok, receipt.message)
            _snapshot, _surface, view_id = wait_view_snapshot(
                canvas, receipt.page_id, timeout=10.0, app=self.app
            )
            self.assertIsNotNone(view_id)
            return workspace.get_page(receipt.page_id), canvas._views[view_id], view_id

        def close(view_id):
            self.assertTrue(workspace.close_view(view_id).ok)
            process_events(self.app, rounds=2)

        # 单层切片页：数据服务给 MAP_2D，必须挂二维渲染面并出图（1.x 主页切片页同口径）。
        slice_cases = (
            ({"slice_axis": 0, "slice_index": 2}, base[2, :, :].T, ky, energy),
            ({"slice_axis": 1, "slice_index": 1}, base[:, 1, :].T, kx, energy),
            ({"slice_axis": 2, "slice_index": 3}, base[:, :, 3].T, kx, ky),
            ({"slice_info": {"axis": 2, "index": 3}}, base[:, :, 3].T, kx, ky),
        )
        for params, expected, x_values, y_values in slice_cases:
            page, attached, view_id = open_page({"frame_index": 0, **params}, "单层切片")
            self.assertEqual(canvas._resolve_surface_kind(provider, page), "2d")
            self.assertIsInstance(attached.surface, BuiltinSurface2D)
            self.assertFalse(str(getattr(attached, "render_error", "") or ""))
            snapshot = attached.surface._snapshot
            self.assertEqual(str(snapshot.kind), "DataKind.MAP_2D")
            np.testing.assert_array_equal(np.asarray(snapshot.array), expected)
            surface = attached.surface
            surface.canvas.draw()
            self.assertEqual(len(surface.ax.images), 1)
            for axis_obj, values in ((surface.ax.xaxis, x_values), (surface.ax.yaxis, y_values)):
                start, end = float(values[0]), float(values[-1])
                for tick in axis_obj.get_majorticklocs():
                    self.assertAlmostEqual(
                        float(axis_obj.get_major_formatter()(tick)),
                        start + float(tick) * (end - start),
                    )
            # 二维工具栏：三维切片入口与视角预设不再出现。
            self.assertTrue(
                wait_until(
                    lambda: not host.entry_visible("builtin.slicing:slice_xy")
                    and not host.entry_visible("builtin.display_controls:preset_3d"),
                    timeout=8.0,
                    app=self.app,
                )
            )
            # 二维切片页不是三维体数据，不列为 Blender 候选。
            candidates = {item.page_id for item in list_blender_pages(export_ctx)}
            self.assertIn(home.page_id, candidates)
            self.assertNotIn(page.page_id, candidates)
            close(view_id)

        # 单层裁剪 / 普通 3D 裁剪 / 置空：取数仍是三维体，保持 3D 渲染面与 3D 工具栏。
        crop_cases = (
            (
                "单层裁剪",
                (float(kx[1]), float(kx[2]), float(ky[0]), float(ky[1]),
                 float(energy[2]), float(energy[2])),
                "crop",
                (2, 2, 1),
                False,
            ),
            (
                "普通裁剪",
                (float(kx[1]), float(kx[2]), float(ky[0]), float(ky[1]),
                 float(min(energy[1], energy[3])), float(max(energy[1], energy[3]))),
                "crop",
                (2, 2, 3),
                True,
            ),
            (
                "置空",
                (float(kx[1]), float(kx[2]), float(ky[0]), float(ky[1]),
                 float(min(energy[1], energy[3])), float(max(energy[1], energy[3]))),
                "erase",
                (4, 3, 5),
                True,
            ),
        )
        for title, bounds, operation, shape, slice_tool in crop_cases:
            page, attached, view_id = open_page(
                {"frame_index": 0, "crop_regions": [
                    {"view": "3d", "axes": ("X", "Y", "E"),
                     "bounds": bounds, "operation": operation}]},
                title,
            )
            self.assertEqual(canvas._resolve_surface_kind(provider, page), "3d")
            self.assertIsInstance(attached.surface, BuiltinSurface3D)
            self.assertFalse(str(getattr(attached, "render_error", "") or ""))
            self.assertEqual(
                tuple(np.asarray(attached.surface._snapshot.array).shape), shape
            )
            # 单层裁剪页按 1.x 口径处于切片态：三维切片入口隐藏；普通裁剪与置空保持可见。
            self.assertTrue(
                wait_until(
                    lambda: host.entry_visible("builtin.slicing:slice_xy") is slice_tool,
                    timeout=8.0,
                    app=self.app,
                )
            )
            close(view_id)

    # ------------------------------------------------------------------ 2e
    def test_home_slice_page_2d_crop_and_erase_reach_the_rendered_slice(self):
        _window, _shell, workspace, canvas, fixture, source_id, _home = self.boot()
        from bandscope.contracts.services import EXT_CANVAS_TOOLS
        from bandscope.core.crop_model import CropSelection
        from bandscope.kernel.caller import caller_scope

        instance = self.runtime.active_instance("builtin.crop_selection")
        manager = None
        with caller_scope(instance.plugin_id, context=instance.context):
            for item in self.runtime.extensions.contributions(EXT_CANVAS_TOOLS):
                manager = getattr(item, "manager", None) or manager
        self.assertIsNotNone(manager)

        base = np.asarray(fixture["data"], dtype=np.float32)[..., 0]
        kx, ky = fixture["kx"], fixture["ky"]
        created = workspace.create_page(
            "builtin:home",
            source_id=source_id,
            params={"frame_index": 0, "slice_axis": 2, "slice_index": 3},
            title="单层切片",
            open_view=True,
            activate=True,
        )
        self.assertTrue(created.ok, created.message)
        parent, _surface, view_id = wait_view_snapshot(
            canvas, created.page_id, timeout=10.0, app=self.app
        )
        np.testing.assert_array_equal(parent.array, base[:, :, 3].T)
        host = _window.slot_host("canvas.floating_toolbar")
        crop = host.widgets_for_item("anchor:tool.crop")[0]
        crop.click()
        process_events(self.app, rounds=5)
        self.assertTrue(manager.crop_controller.popup.isVisible())
        self.assertTrue(_surface.overlay_artists)
        crop.click()
        process_events(self.app, rounds=3)
        self.assertFalse(manager.crop_controller.popup.isVisible())
        self.assertFalse(_surface.overlay_artists)

        def apply(operation, page_id, view, bounds, axes=("X", "Y")):
            selection = CropSelection("2d", axes, bounds)
            result = manager.execute_crop(view, operation, selection=selection)
            self.assertTrue(result.ok, result.message)
            page = workspace.get_page(result.page_id)
            self.assertEqual(page.page_kind, "builtin:home")
            snapshot, _surface2, new_view = wait_view_snapshot(
                canvas, page.page_id, timeout=10.0, app=self.app
            )
            self.assertIsNotNone(snapshot)
            self.assertIsNone(canvas._views[new_view].render_error)
            return page, snapshot, new_view

        # 裁剪：X 全域、Y 取 ky[0..1]，数值与坐标都要落到渲染结果里。
        child, child_snapshot, child_view = apply(
            "crop", created.page_id, view_id,
            (float(kx[0]), float(kx[3]), float(ky[0]), float(ky[1])),
        )
        self.assertEqual(len(child.provenance["params"]["crop_regions"]), 1)
        np.testing.assert_array_equal(child_snapshot.array, base[:, 0:2, 3].T)
        np.testing.assert_allclose(child_snapshot.axes[0].values, kx)
        np.testing.assert_allclose(child_snapshot.axes[1].values, ky[0:2])

        # 置空：形状不变，选中区域变为无效值。
        erased, erased_snapshot, erased_view = apply(
            "erase", child.page_id, child_view,
            (float(kx[1]), float(kx[2]), float(ky[0]), float(ky[1])),
        )
        self.assertEqual(len(erased.provenance["params"]["crop_regions"]), 2)
        expected = base[:, 0:2, 3].T.copy()
        expected[:, 1:3] = np.nan
        self.assertEqual(erased_snapshot.array.shape, expected.shape)
        np.testing.assert_array_equal(erased_snapshot.array[:, 1:3], expected[:, 1:3])
        np.testing.assert_array_equal(erased_snapshot.array[:, 0], expected[:, 0])
        np.testing.assert_array_equal(erased_snapshot.array[:, 3], expected[:, 3])

        # 置空后再裁剪：区域按完整网格索引定位，无效值随数据保留。
        recropped, recropped_snapshot, _view = apply(
            "crop", erased.page_id, erased_view,
            (float(kx[2]), float(kx[3]), float(ky[0]), float(ky[1])),
        )
        self.assertEqual(len(recropped.provenance["params"]["crop_regions"]), 3)
        np.testing.assert_allclose(recropped_snapshot.axes[0].values, kx[2:4])
        np.testing.assert_allclose(recropped_snapshot.axes[1].values, ky[0:2])
        self.assertEqual(recropped_snapshot.array.shape, (2, 2))
        self.assertTrue(np.all(np.isnan(recropped_snapshot.array[:, 0])))
        np.testing.assert_array_equal(recropped_snapshot.array[:, 1], base[3, 0:2, 3])

        # Y 方向单层切片（X-E 平面，E 为降序轴）：裁剪按完整网格索引定位，轴方向保持。
        for view in list(workspace.list_views()):
            self.assertTrue(workspace.close_view(view.view_id).ok)
        process_events(self.app, rounds=2)
        energy = fixture["E"]
        y_created = workspace.create_page(
            "builtin:home",
            source_id=source_id,
            params={"frame_index": 0, "slice_axis": 1, "slice_index": 1},
            title="单层切片 Y",
            open_view=True,
            activate=True,
        )
        self.assertTrue(y_created.ok, y_created.message)
        y_parent, _y_surface, y_view = wait_view_snapshot(
            canvas, y_created.page_id, timeout=10.0, app=self.app
        )
        np.testing.assert_array_equal(y_parent.array, base[:, 1, :].T)
        y_child, y_snapshot, _y_child_view = apply(
            "crop", y_created.page_id, y_view,
            (float(kx[1]), float(kx[2]),
             float(min(energy[1], energy[3])), float(max(energy[1], energy[3]))),
            axes=("X", "E"),
        )
        self.assertEqual(len(y_child.provenance["params"]["crop_regions"]), 1)
        np.testing.assert_array_equal(y_snapshot.array, base[1:3, 1, 1:4].T)
        np.testing.assert_allclose(y_snapshot.axes[0].values, kx[1:3])
        np.testing.assert_allclose(y_snapshot.axes[1].values, energy[1:4])


if __name__ == "__main__":
    unittest.main()
