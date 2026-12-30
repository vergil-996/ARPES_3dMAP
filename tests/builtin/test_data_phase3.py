# -*- coding: utf-8 -*-
"""Phase 3 数据插件回归：单一数据源切换器入口、自动主页（G2-001/G3-028）、摘要卡字段（G2-008）。

全部离屏 + 合成 NPZ + 临时目录；不读取真实实验文件。
"""
from __future__ import annotations

import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("MPLBACKEND", "Agg")

import numpy as np
from PyQt5.QtWidgets import QComboBox

from bandscope.builtin.data import ui_bridge
from bandscope.builtin.data import widgets as data_widgets
from bandscope.builtin.data.widgets import OpenDataButton
from bandscope.contracts.services import (
    CORE_CANVAS,
    CORE_DATA,
    CORE_SHELL,
    CORE_WORKSPACE,
    EVENT_DATA_SOURCE_LOADED,
    EXT_UI_SLOTS,
    WorkspaceReceipt,
)
from tests.builtin.test_display_controls_support import (
    boot_wave2_runtime,
    ensure_app,
    process_events,
    write_synthetic_4d,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
COMMAND_LOAD_SOURCE = "builtin.data.load_source"


def write_static_3d(path: Path) -> Path:
    shape = (4, 3, 5)
    data = (np.arange(np.prod(shape), dtype=np.float32).reshape(shape) / 7.0).astype(np.float32)
    np.savez(
        str(path),
        sample=data,
        kx=np.array([-1.6, -0.4, 0.4, 1.6], dtype=np.float64),
        ky=np.array([-2.0, 0.0, 2.0], dtype=np.float64),
        E=np.array([1.6, 0.8, 0.0, -0.8, -1.6], dtype=np.float64),
        axis_order=np.asarray(["X", "Y", "E"]),
        kx_unit=np.asarray(["Å⁻¹"]),
        ky_unit=np.asarray(["Å⁻¹"]),
        E_unit=np.asarray(["eV"]),
    )
    return path


def write_ambiguous_4d(path: Path) -> Path:
    """等长 Kx/Ky 触发 warnings 与 needs_confirmation（G2-008 待确认标记）。"""
    raw = np.arange(3 * 3 * 2 * 4, dtype=np.float32).reshape(3, 3, 2, 4)
    np.savez(
        str(path),
        sample=raw,
        kx=np.arange(3, dtype=np.float64),
        ky=np.arange(3, dtype=np.float64),
        E=np.arange(2, dtype=np.float64),
        time=np.arange(4, dtype=np.float64),
    )
    return path


class DataPhase3Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="bandscope-data-phase3-")
        self.tmp_root = Path(self._tmp.name)
        self.runtime = None
        self.window = None

    def tearDown(self):
        if self.runtime is not None:
            try:
                self.runtime.shutdown()
            except Exception:
                pass
            self.runtime = None
        process_events(self.app, rounds=5)
        self._tmp.cleanup()

    def boot(self, *, show_window: bool = False):
        runtime, receipt = boot_wave2_runtime(self.tmp_root)
        self.runtime = runtime
        self.assertTrue(receipt.ok, receipt.to_dict())
        self.shell = runtime.services.lookup(CORE_SHELL)
        self.workspace = runtime.services.lookup(CORE_WORKSPACE)
        self.data = runtime.services.lookup(CORE_DATA)
        self.assertIsNotNone(self.shell)
        self.assertIsNotNone(self.workspace)
        self.assertIsNotNone(self.data)
        self.controller = runtime.active_instance("builtin.data").plugin.ui_controller
        self.assertIsNotNone(self.controller)
        if show_window:
            self.window = self.shell._ensure_window_raw()
            self.window.resize(1280, 800)
            self.window.show()
            process_events(self.app)
        return runtime

    # ------------------------------------------------------------------ 辅助
    def load_via_command(self, path, **kwargs):
        receipt = self.shell.execute_command(
            COMMAND_LOAD_SOURCE, path=str(path), **kwargs
        )
        self.assertTrue(receipt.ok, receipt)
        self.assertIsNotNone(receipt.result)
        self.assertTrue(receipt.result.ok, receipt.result)
        return str(receipt.result.source_id)

    def open_via_button(self, path, timeout: float = 10.0):
        host = self.window.slot_host("top_toolbar.left")
        cell = host.anchor_cell("anchor:tb.open_data")
        self.assertIsNotNone(cell)
        buttons = cell.findChildren(OpenDataButton)
        self.assertTrue(buttons)
        button = buttons[0]
        button.file_picker = lambda _parent: str(path)
        button.click()
        deadline = time.monotonic() + float(timeout)
        while time.monotonic() < deadline:
            process_events(self.app)
            if not button.is_loading:
                break
            time.sleep(0.005)
        process_events(self.app)
        self.assertFalse(button.is_loading, "打开数据在超时前未完成")
        self.assertIsNotNone(button.last_outcome)
        self.assertTrue(button.last_outcome.receipt.ok, button.last_outcome.receipt)
        return button.last_outcome

    # ------------------------------------------------------------------ G2-009 单一切换器入口
    def test_data_plugin_has_no_source_switcher_contribution(self):
        payload = json.loads(
            (REPO_ROOT / "bandscope" / "builtin" / "data" / "plugin.json").read_text(
                encoding="utf-8"
            )
        )
        slots = payload["contributes"]["ui_slots"]
        self.assertEqual(list(slots), ["anchor:tb.open_data"])
        self.assertNotIn("anchor:tb.source_switcher", slots)

        contributions = ui_bridge.build_slot_contributions()
        self.assertEqual([item.item_id for item in contributions], ["anchor:tb.open_data"])
        self.assertFalse(hasattr(ui_bridge, "SLOT_SOURCE_SWITCHER"))
        self.assertFalse(hasattr(ui_bridge, "create_source_switcher"))
        self.assertFalse(hasattr(data_widgets, "SourceSwitcherWidget"))

        self.boot(show_window=True)
        data_items = [
            item.item_id
            for item in self.runtime.extensions.contributions(EXT_UI_SLOTS)
            if getattr(getattr(item, "widget_factory", None), "__module__", "")
            == "bandscope.builtin.data.ui_bridge"
        ]
        self.assertEqual(data_items, ["anchor:tb.open_data"])
        # 全部已激活插件中，数据源切换器槽位只有一个贡献者（builtin.workspace 唯一入口）。
        switcher_items = [
            item
            for item in self.runtime.extensions.contributions(EXT_UI_SLOTS)
            if item.item_id == "anchor:tb.source_switcher"
        ]
        self.assertEqual(len(switcher_items), 1)
        self.assertNotEqual(
            getattr(getattr(switcher_items[0], "widget_factory", None), "__module__", ""),
            "bandscope.builtin.data.ui_bridge",
        )
        host = self.window.slot_host("top_toolbar.left")
        self.assertFalse(
            [
                combo
                for combo in host.findChildren(QComboBox)
                if combo.objectName() == "data_source_switcher"
            ]
        )

    # ------------------------------------------------------------------ G2-001 / G3-028 自动主页
    def test_static_3d_shell_command_auto_opens_home_without_frame_index(self):
        self.boot()
        path = write_static_3d(self.tmp_root / "static_3d.npz")
        source_id = self.load_via_command(path, display_name="静态 3D")

        self.assertEqual(len(list(self.data.list_sources())), 1)
        records = list(self.workspace.list_sources())
        self.assertEqual(len(records), 1)
        self.assertEqual(str(records[0].display_name), "静态 3D")

        pages = list(self.workspace.list_pages(source_id))
        self.assertEqual(len(pages), 1)
        home = pages[0]
        self.assertEqual(home.page_kind, "builtin:home")
        self.assertEqual(home.title, "静态 3D")
        self.assertIsNone(home.parent_page_id)
        params = dict(home.provenance.get("params") or {})
        self.assertNotIn("frame_index", params)

        views = list(self.workspace.list_views())
        self.assertEqual(len(views), 1)
        self.assertEqual(views[0].page_id, home.page_id)
        self.assertEqual(views[0].source_id, source_id)
        self.assertEqual(self.workspace.active_view().view_id, views[0].view_id)
        self.assertEqual(self.workspace.active_page().page_id, home.page_id)

    def test_4d_button_auto_open_second_load_dedupes_title_and_switches_grid(self):
        self.boot(show_window=True)
        fixture = write_synthetic_4d(
            self.tmp_root / "same.npz", shape=(4, 3, 5, 4)
        )

        self.open_via_button(fixture["path"])
        sources = list(self.data.list_sources())
        self.assertEqual(len(sources), 1)
        first_id = str(sources[0].source_id)
        first_pages = list(self.workspace.list_pages(first_id))
        self.assertEqual(len(first_pages), 1)
        first_home = first_pages[0]
        self.assertEqual(first_home.page_kind, "builtin:home")
        self.assertEqual(first_home.title, "same")
        self.assertEqual((first_home.provenance.get("params") or {}).get("frame_index"), 0)
        self.assertEqual(len(list(self.workspace.list_views())), 1)
        self.assertEqual(self.workspace.active_page().page_id, first_home.page_id)

        first_view = self.workspace.active_view()
        # 重名文件再加载：源名去重为 same_2，主页在自己的网格中打开。
        self.open_via_button(fixture["path"])
        records = list(self.workspace.list_sources())
        self.assertEqual([str(item.display_name) for item in records], ["same", "same_2"])
        self.assertEqual(len(list(self.data.list_sources())), 2)
        second_id = str(records[1].source_id)
        self.assertNotEqual(second_id, first_id)
        second_pages = list(self.workspace.list_pages(second_id))
        self.assertEqual(len(second_pages), 1)
        second_home = second_pages[0]
        self.assertEqual(second_home.page_kind, "builtin:home")
        self.assertEqual(second_home.title, "same_2")
        self.assertEqual((second_home.provenance.get("params") or {}).get("frame_index"), 0)
        # 旧源页面保留在页面树（会话）中
        self.assertEqual(
            [page.title for page in self.workspace.list_pages(first_id)], ["same"]
        )
        views = list(self.workspace.list_views())
        self.assertEqual(len(views), 1)
        self.assertEqual(views[0].page_id, second_home.page_id)
        self.assertEqual(views[0].source_id, second_id)
        self.assertNotEqual(views[0].view_id, first_view.view_id)
        self.assertEqual(self.workspace.active_page().page_id, second_home.page_id)

    def test_open_button_and_source_switcher_restore_each_sources_tree_and_grid(self):
        self.boot(show_window=True)
        ws = self.workspace
        canvas = self.runtime.services.lookup(CORE_CANVAS)
        service = self.runtime.active_instance("builtin.workspace").plugin.service
        tree = service._left_panel.page_tree
        grid = service._view_grid
        switcher = service._source_switcher_group.switcher

        def select_source(source_id):
            index = switcher.findData(source_id)
            self.assertGreaterEqual(index, 0)
            switcher.setCurrentIndex(index)

        def assert_layout(source_id, tree_pages, grid_pages, focused, *, zoomed):
            process_events(self.app)
            self.assertEqual(switcher.current_session_id(), source_id)
            self.assertEqual(self.data.active_source_id(), source_id)
            self.assertEqual(tree.visible_page_ids(), tree_pages)
            views = list(ws.list_views())
            self.assertEqual([view.page_id for view in views], grid_pages)
            self.assertEqual(grid.view_ids(), [view.view_id for view in views])
            self.assertEqual(set(canvas.attached_views()), set(grid.view_ids()))
            for view in views:
                snapshot = canvas.capture_view_snapshot(view.view_id)
                self.assertIsNotNone(snapshot)
                np.testing.assert_allclose(snapshot.array, expected[view.page_id])
            self.assertEqual(ws.active_page().page_id, focused)
            self.assertEqual(grid.active_view_id, ws.active_view().view_id)
            self.assertEqual(grid.is_zoomed(), zoomed)
            self.assertEqual(
                grid.visible_view_ids(), [grid.active_view_id] if zoomed else grid.view_ids()
            )

        fixture_a = write_synthetic_4d(self.tmp_root / "A.npz")
        fixture_b = write_synthetic_4d(self.tmp_root / "B.npz", shape=(3, 6, 4, 5))
        source_a = self.open_via_button(fixture_a["path"]).receipt.source_id
        home_a = ws.active_view()
        copy_a = ws.duplicate_page(home_a.page_id, activate=False)
        self.assertTrue(copy_a.ok, copy_a)
        self.assertTrue(ws.swap_views(home_a.view_id, copy_a.view_id).ok)
        self.assertTrue(ws.activate_view(copy_a.view_id).ok)
        self.assertTrue(ws.update_page_params(copy_a.page_id, {"frame_index": 2}).ok)
        self.assertTrue(ws.set_view_zoomed(copy_a.view_id, True).ok)
        expected = {home_a.page_id: fixture_a["data"][..., 0], copy_a.page_id: fixture_a["data"][..., 2]}
        pages_a = [home_a.page_id, copy_a.page_id]
        assert_layout(source_a, pages_a, pages_a[::-1], copy_a.page_id, zoomed=True)

        source_b = self.open_via_button(fixture_b["path"]).receipt.source_id
        (home_b,) = ws.list_pages(source_b)
        expected[home_b.page_id] = fixture_b["data"][..., 0]
        assert_layout(source_b, [home_b.page_id], [home_b.page_id], home_b.page_id, zoomed=False)
        copy_b = ws.duplicate_page(home_b.page_id)
        self.assertTrue(copy_b.ok, copy_b)
        expected[copy_b.page_id] = expected[home_b.page_id]
        pages_b = [home_b.page_id, copy_b.page_id]
        assert_layout(source_b, pages_b, pages_b, copy_b.page_id, zoomed=False)

        select_source(source_a)
        assert_layout(source_a, pages_a, pages_a[::-1], copy_a.page_id, zoomed=True)
        select_source(source_b)
        assert_layout(source_b, pages_b, pages_b, copy_b.page_id, zoomed=False)

    def test_recipe_auto_open_false_creates_no_page_or_view(self):
        self.boot()
        fixture = write_synthetic_4d(self.tmp_root / "recipe.npz")
        source_id = self.load_via_command(
            fixture["path"], display_name="配方源", auto_open=False
        )
        self.assertEqual(len(list(self.data.list_sources())), 1)
        self.assertEqual(len(list(self.workspace.list_sources())), 1)
        self.assertEqual(len(list(self.workspace.list_pages(source_id))), 0)
        self.assertEqual(len(list(self.workspace.list_views())), 0)

        # 界面控制器走命令且 auto_open=False 同样不建页
        outcome_receipt = self.controller.load_source_via_command(
            str(fixture["path"]), display_name="命令关闭", auto_open=False
        )
        self.assertTrue(outcome_receipt.ok, outcome_receipt)
        self.assertEqual(len(list(self.data.list_sources())), 2)
        self.assertEqual(len(list(self.workspace.list_pages())), 0)
        self.assertEqual(len(list(self.workspace.list_views())), 0)

    def test_existing_home_is_reused_not_duplicated(self):
        self.boot()
        fixture = write_synthetic_4d(self.tmp_root / "existing.npz")
        source_id = self.load_via_command(
            fixture["path"], display_name="已有主页", auto_open=False
        )
        created = self.workspace.create_page(
            "builtin:home",
            source_id=source_id,
            params={"frame_index": 0},
            title="已有主页",
            open_view=True,
            activate=True,
        )
        self.assertTrue(created.ok, created)
        self.assertEqual(len(list(self.workspace.list_pages(source_id))), 1)
        self.assertEqual(len(list(self.workspace.list_views())), 1)
        # 模拟重试自动打开：复用已有主页与视图，不新建页面或视图。
        self.controller._pending_auto_open[source_id] = {"has_scan_axis": True}
        receipt = self.controller._try_auto_open_home(source_id)
        self.assertTrue(receipt.ok, receipt)
        self.assertEqual(len(list(self.workspace.list_pages(source_id))), 1)
        self.assertEqual(len(list(self.workspace.list_views())), 1)
        self.assertEqual(self.workspace.active_page().page_id, created.page_id)

    def test_auto_open_reuses_six_views_and_surfaces_view_limit_receipt(self):
        self.boot()
        for _ in range(6):
            opened = self.workspace.open_empty_view()
            self.assertTrue(opened.ok, opened)
        self.assertEqual(len(list(self.workspace.list_views())), 6)

        fixture = write_synthetic_4d(self.tmp_root / "six_views.npz")
        source_id = self.load_via_command(fixture["path"], display_name="六视图源")
        self.assertEqual(len(list(self.workspace.list_views())), 6)
        pages = list(self.workspace.list_pages(source_id))
        self.assertEqual(len(pages), 1)
        self.assertEqual(pages[0].page_kind, "builtin:home")
        self.assertEqual(self.workspace.active_page().page_id, pages[0].page_id)
        self.assertEqual(self.controller.notices, [])

        # 强制工作区回执 view_limit：必须给出可见提示，不得静默失败。
        second = write_synthetic_4d(self.tmp_root / "limit.npz")
        limit_receipt = WorkspaceReceipt(
            ok=False,
            code="view_limit",
            message="当前已有 6 个视图，已达到最多 6 个视图上限。",
            page_registered=True,
            view_opened=False,
        )
        with mock.patch.object(
            self.workspace, "create_page", return_value=limit_receipt
        ):
            receipt = self.shell.execute_command(
                COMMAND_LOAD_SOURCE,
                path=str(second["path"]),
                display_name="超限源",
            )
            self.assertTrue(receipt.ok, receipt)
            self.assertTrue(receipt.result.ok, receipt.result)
        self.assertTrue(self.controller.notices)
        level, message = self.controller.notices[-1]
        self.assertEqual(level, "warning")
        self.assertIn("6 个视图", message)

    # ------------------------------------------------------------------ G2-008 摘要字段与原地改轴刷新
    def test_summary_fields_and_in_place_axis_change_refresh(self):
        self.boot()
        events = []
        subscription = self.runtime.events.subscribe(
            EVENT_DATA_SOURCE_LOADED, lambda payload: events.append(dict(payload))
        )
        try:
            fixture = write_synthetic_4d(self.tmp_root / "summary.npz")
            source_id = self.load_via_command(fixture["path"], display_name="摘要源")
            self.assertEqual(len(events), 1)
            initial_event = events[0]
            self.assertFalse(bool(initial_event.get("updated")))
            self.assertTrue(bool(initial_event.get("auto_open")))
            for key in (
                "backend",
                "assignment_summary",
                "needs_confirmation",
                "warnings",
            ):
                self.assertIn(key, initial_event)

            summary = self.data.source_summary(source_id)
            self.assertEqual(summary["source_id"], source_id)
            self.assertEqual(summary["display_name"], "摘要源")
            self.assertEqual(summary["file_name"], "summary.npz")
            self.assertEqual(summary["shape"], (4, 3, 5, 4))
            self.assertEqual(summary["dims"], ("X", "Y", "E", "T"))
            self.assertGreater(int(summary["data_generation"]), 0)
            self.assertTrue(summary["backend"])
            self.assertEqual(
                summary["backend"],
                self.runtime.active_instance("builtin.data").plugin.compute_service.active_backend(),
            )
            self.assertIn("Kx:", summary["assignment_summary"])
            self.assertIn("Ky:", summary["assignment_summary"])
            self.assertIn("E:", summary["assignment_summary"])
            self.assertIn("Delay:", summary["assignment_summary"])
            self.assertFalse(summary["needs_confirmation"])
            self.assertEqual(tuple(summary["warnings"]), ())

            events.clear()
            assignment = self.data.get_assignment(source_id)
            assignment.axis_roles["X"], assignment.axis_roles["Y"] = (
                assignment.axis_roles["Y"],
                assignment.axis_roles["X"],
            )
            assignment.coord_keys["X"], assignment.coord_keys["Y"] = (
                assignment.coord_keys["Y"],
                assignment.coord_keys["X"],
            )
            receipt = self.data.reassign_axes(source_id, assignment)
            self.assertTrue(receipt.ok, receipt)
            self.assertEqual(len(list(self.data.list_sources())), 1)

            updated = self.data.source_summary(source_id)
            self.assertIn("Kx:维2", updated["assignment_summary"])
            self.assertIn("Ky:维1", updated["assignment_summary"])
            self.assertGreater(
                int(updated["data_generation"]), int(summary["data_generation"])
            )
            self.assertEqual(len(events), 1)
            event = events[0]
            self.assertEqual(event["source_id"], source_id)
            self.assertTrue(bool(event.get("updated")))
            self.assertFalse(bool(event.get("auto_open")))
            self.assertEqual(event["assignment_summary"], updated["assignment_summary"])
            self.assertEqual(event["needs_confirmation"], updated["needs_confirmation"])
            self.assertEqual(tuple(event["warnings"]), tuple(updated["warnings"]))
            self.assertEqual(event["backend"], updated["backend"])
        finally:
            subscription.release()

    def test_summary_reports_needs_confirmation_and_warnings(self):
        self.boot()
        path = write_ambiguous_4d(self.tmp_root / "ambiguous.npz")
        source_id = self.load_via_command(path, display_name="待确认源")
        summary = self.data.source_summary(source_id)
        self.assertTrue(summary["needs_confirmation"])
        self.assertTrue(
            any("Kx、Ky 等长" in str(item) for item in summary["warnings"]),
            summary["warnings"],
        )
        self.assertIn("Kx:", summary["assignment_summary"])
        self.assertIn("Ky:", summary["assignment_summary"])


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
