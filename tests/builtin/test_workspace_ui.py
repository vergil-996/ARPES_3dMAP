# -*- coding: utf-8 -*-
"""``builtin.workspace`` 区域控件离屏测试：页面树 + 数据源切换、空槽引导、拖放与清理。"""
from __future__ import annotations

import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtCore import QMimeData, QPoint, Qt
from PyQt5.QtGui import QDropEvent
from PyQt5.QtWidgets import QApplication, QVBoxLayout, QWidget

from bandscope.builtin.workspace.widgets import (
    EmptySlotGuide,
    WorkspaceLeftPanel,
    WorkspaceViewGrid,
)
from bandscope.contracts.errors import StalePluginInstanceError
from bandscope.contracts.services import CORE_WORKSPACE, EVENT_SHELL_THEME_CHANGED, EXT_SHELL_REGIONS
from bandscope.ui import theme
from bandscope.builtin.workspace.view_grid import PAGE_MIME, VIEW_MIME
from tests.builtin.test_workspace_support import (
    FakeCanvasService,
    SynthPageTypeProvider,
    make_workspace,
)


class WorkspaceUiFixture(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        theme.apply_siui_palette()

    def setUp(self):
        providers = [
            SynthPageTypeProvider("test:source", display_name="源页"),
            SynthPageTypeProvider("test:child", display_name="子页"),
            SynthPageTypeProvider("test:free", display_name="自由页", requires_source=False),
        ]
        self.env = make_workspace(providers, use_widgets=True)
        self.ws = self.env.proxy
        self.host = QWidget()
        self.layout = QVBoxLayout(self.host)
        regions = {
            item.region_id: item
            for item in self.env.kernel.contributions(EXT_SHELL_REGIONS)
        }
        self.assertIn("region.left.pages", regions)
        self.assertIn("region.center.views", regions)
        context = self.env.workspace_instance.context
        self.panel = regions["region.left.pages"].factory(self.host, context)
        self.grid = regions["region.center.views"].factory(self.host, context)
        self.layout.addWidget(self.panel)
        self.layout.addWidget(self.grid)
        self.host.resize(1100, 720)
        self.host.show()
        QApplication.processEvents()

    def tearDown(self):
        if self.env.workspace_instance.active:
            self.env.workspace_instance.deactivate()
        self.host.close()
        self.host.deleteLater()
        QApplication.processEvents()

    def process(self):
        QApplication.processEvents()
        QApplication.processEvents()

    def drop(self, mime_type, payload, position):
        mime = QMimeData()
        mime.setData(mime_type, str(payload).encode("utf-8"))
        event = QDropEvent(
            QPoint(position),
            Qt.CopyAction | Qt.MoveAction,
            mime,
            Qt.LeftButton,
            Qt.NoModifier,
        )
        self.grid.dropEvent(event)
        return event

    def guides_for(self, view_id):
        return [
            guide
            for guide in self.grid.findChildren(EmptySlotGuide)
            if guide.view_id == str(view_id)
        ]

    def test_regions_widgets_and_dual_source_switch_via_ui(self):
        self.assertIsInstance(self.panel, WorkspaceLeftPanel)
        self.assertIsInstance(self.grid, WorkspaceViewGrid)
        self.assertTrue(self.env.workspace_instance.active)

        self.assertTrue(self.ws.register_source(source_id="A", display_name="甲").ok)
        self.assertTrue(self.ws.register_source(source_id="B", display_name="乙").ok)
        page_a = self.ws.create_page(
            "test:source", source_id="A", title="甲主页", open_view=True, activate=True
        )
        self.assertTrue(page_a.ok, page_a.message)
        page_b = self.ws.create_page("test:source", source_id="B", title="乙主页", activate=False)
        self.assertTrue(page_b.ok)
        page_free = self.ws.create_page("test:free", source_id=None, title="自由台", activate=False)
        self.assertTrue(page_free.ok)
        self.process()

        self.assertEqual(
            self.panel.source_bar.items(),
            [("A", "甲"), ("B", "乙")],
        )
        self.assertTrue(self.panel.source_bar.is_expanded())
        tree = self.panel.page_tree
        self.assertEqual(tree.visible_page_ids(), [page_a.page_id, page_free.page_id])
        self.assertIn("甲主页", tree.entry_titles())
        self.assertIn("自由台", tree.entry_titles())
        self.assertEqual(self.grid.view_ids(), [page_a.view_id])
        self.assertEqual(self.grid.active_view_id, page_a.view_id)
        self.assertEqual(self.ws.active_source_id(), "A")

        index = self.panel.source_bar.switcher.findData("B")
        self.assertGreaterEqual(index, 0)
        self.panel.source_bar.switcher.setCurrentIndex(index)
        self.process()

        self.assertEqual(self.ws.active_source_id(), "B")
        self.assertEqual(
            tree.visible_page_ids(),
            [page_b.page_id, page_free.page_id],
        )
        self.assertNotIn(page_a.page_id, tree.visible_page_ids())
        self.assertEqual([v.page_id for v in self.ws.list_views()], [page_b.page_id])
        self.assertEqual([v.page_id for v in self.ws.list_pages("A")], [page_a.page_id])
        self.assertEqual(self.env.canvas.attach_calls[-1][1], page_b.page_id)
        view_b = self.ws.active_view()
        self.assertNotEqual(view_b.view_id, page_a.view_id)
        self.assertEqual(self.env.canvas.attached_views(), (view_b.view_id,))
        self.panel.source_bar.switcher.setCurrentIndex(self.panel.source_bar.switcher.findData("A"))
        self.process()
        self.assertEqual(self.grid.view_ids(), [page_a.view_id])
        self.assertEqual(self.env.canvas.attached_views(), (page_a.view_id,))
        self.assertEqual(self.ws.active_page().page_id, page_a.page_id)

    def test_empty_slot_picker_drop_and_close_via_grid(self):
        self.assertTrue(self.ws.register_source(source_id="A", display_name="甲").ok)
        p1 = self.ws.create_page("test:source", source_id="A", title="页一")
        self.assertTrue(p1.ok)
        p2 = self.ws.create_page(
            "test:child", source_id="A", parent_page_id=p1.page_id, title="页二"
        )
        self.assertTrue(p2.ok)
        empty = self.ws.open_empty_view(activate=True)
        self.assertTrue(empty.ok)
        self.process()

        self.assertEqual(self.grid.view_ids(), [empty.view_id])
        self.assertEqual(self.grid.active_view_id, empty.view_id)
        guides = self.guides_for(empty.view_id)
        self.assertEqual(len(guides), 1)
        guide = guides[0]
        self.assertEqual(set(guide.bindable_page_ids()), {p1.page_id, p2.page_id})
        self.assertTrue(guide.bind_page(p2.page_id))
        self.process()

        self.assertEqual([v.page_id for v in self.ws.list_views()], [p2.page_id])
        self.assertEqual(self.env.canvas.attach_calls[-1][:2], (empty.view_id, p2.page_id))
        self.assertEqual(self.ws.active_page().page_id, p2.page_id)
        self.assertEqual(self.guides_for(empty.view_id), [])
        self.assertEqual(self.grid.view_ids(), [empty.view_id])

        empty2 = self.ws.open_empty_view(activate=False)
        self.assertTrue(empty2.ok)
        self.process()
        self.assertEqual(self.grid.view_ids(), [empty.view_id, empty2.view_id])
        self.assertEqual(len(self.guides_for(empty2.view_id)), 1)

        body_center = self.grid.body_rect(empty2.view_id).center()
        self.drop(PAGE_MIME, p1.page_id, body_center)
        self.process()
        views = self.ws.list_views()
        self.assertEqual([v.page_id for v in views], [p2.page_id, p1.page_id])
        self.assertEqual(views[1].view_state, "bound")
        self.assertEqual(self.env.canvas.attach_calls[-1][:2], (empty2.view_id, p1.page_id))
        self.assertEqual(self.guides_for(empty2.view_id), [])

        self.grid.view_close_requested.emit(empty2.view_id)
        self.process()
        self.assertEqual([v.view_id for v in self.ws.list_views()], [empty.view_id])
        self.assertIsNotNone(self.ws.get_page(p1.page_id))
        self.assertIsNotNone(self.ws.get_page(p2.page_id))
        self.assertIn((empty2.view_id, "view_closed"), self.env.canvas.detach_calls)
        self.assertNotIn(empty2.view_id, self.env.canvas.attached_views())

        # 拖到已占用视图上：按旧工作区语义为页面新建视图（不替换目标视图）
        drop_point = self.grid.body_rect(empty.view_id).center()
        self.drop(PAGE_MIME, p1.page_id, drop_point)
        self.process()
        self.assertEqual(
            [v.page_id for v in self.ws.list_views()],
            [p2.page_id, p1.page_id],
        )
        self.assertEqual(len(self.grid.view_ids()), 2)

    def test_grid_click_focus_swap_drag_and_zoom(self):
        self.assertTrue(self.ws.register_source(source_id="A", display_name="甲").ok)
        p1 = self.ws.create_page("test:source", source_id="A", title="一", open_view=True, activate=True)
        p2 = self.ws.create_page("test:child", source_id="A", parent_page_id=p1.page_id, title="二", open_view=True, activate=True)
        p3 = self.ws.create_page("test:child", source_id="A", parent_page_id=p1.page_id, title="三", open_view=True, activate=False)
        for receipt in (p1, p2, p3):
            self.assertTrue(receipt.ok)
        self.process()
        v1, v2, v3 = p1.view_id, p2.view_id, p3.view_id
        self.assertEqual(self.grid.view_ids(), [v1, v2, v3])
        self.assertEqual(self.ws.active_view().view_id, v2)

        self.grid.view_clicked.emit(v1)
        self.process()
        self.assertEqual(self.ws.active_view().view_id, v1)
        self.assertEqual(self.grid.active_view_id, v1)

        # 真实拖放换位：把 v3 拖到 v1 的格子上
        target_point = self.grid.body_rect(v1).center()
        self.drop(VIEW_MIME, v3, target_point)
        self.process()
        self.assertEqual(self.grid.view_ids(), [v3, v2, v1])
        self.assertEqual([v.view_id for v in self.ws.list_views()], [v3, v2, v1])
        self.assertEqual([v.slot_index for v in self.ws.list_views()], [0, 1, 2])

        zoomed = self.ws.set_view_zoomed(v1, True)
        self.assertTrue(zoomed.ok)
        self.process()
        self.assertTrue(self.grid.is_zoomed())
        self.assertEqual(self.grid.visible_view_ids(), [v1])
        restored = self.ws.set_view_zoomed(v1, False)
        self.assertTrue(restored.ok)
        self.process()
        self.assertFalse(self.grid.is_zoomed())
        self.assertEqual(self.grid.visible_view_ids(), [v3, v2, v1])

        self.grid.view_clicked.emit(v2)
        self.process()
        self.assertEqual(self.ws.active_view().view_id, v2)
        self.assertIn((v2, True), self.env.canvas.focus_calls)
        self.assertIn((v1, False), self.env.canvas.focus_calls)

    def test_tree_delete_signals_theme_event_and_deactivate_cleanup(self):
        self.assertTrue(self.ws.register_source(source_id="A", display_name="甲").ok)
        root = self.ws.create_page("test:source", source_id="A", title="根", open_view=True, activate=True)
        child = self.ws.create_page(
            "test:child", source_id="A", parent_page_id=root.page_id, title="子", open_view=True, activate=True
        )
        self.assertTrue(root.ok and child.ok)
        self.process()

        self.env.workspace_instance.context.publish(EVENT_SHELL_THEME_CHANGED, {"theme": "light"})
        self.process()

        self.panel.page_tree.delete_requested.emit(root.page_id)
        self.process()
        self.assertIsNotNone(self.ws.get_page(root.page_id))
        self.assertEqual(len(self.ws.list_pages("A")), 2)

        self.panel.page_tree.delete_requested.emit(child.page_id)
        self.process()
        self.assertIsNone(self.ws.get_page(child.page_id))
        self.assertEqual([p.page_id for p in self.ws.list_pages("A")], [root.page_id])
        self.assertEqual([v.page_id for v in self.ws.list_views()], [root.page_id])
        self.assertIn(child.view_id, [vid for vid, _ in self.env.canvas.detach_calls])

        self.env.workspace_instance.deactivate()
        self.process()
        self.assertEqual(self.env.canvas.attached_views(), ())
        self.assertEqual(self.env.canvas.detach_calls[-1][1], "plugin_unloaded")
        self.assertEqual(self.env.kernel.contributions(EXT_SHELL_REGIONS), [])
        self.assertIsNone(self.env.kernel.service(CORE_WORKSPACE))
        with self.assertRaises(StalePluginInstanceError):
            self.env.workspace_instance.context.get_service(CORE_WORKSPACE)


if __name__ == "__main__":
    unittest.main()
