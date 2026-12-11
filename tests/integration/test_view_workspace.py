# -*- coding: utf-8 -*-
"""视图对象与页面记录的协作：拖入建视图、关视图不删页、点选激活、交换与生命周期。

只用 ``ResultWorkspace`` 与合成页面树，不需要 OpenGL；渲染面是普通 ``QWidget``。
"""
import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtGui import QPixmap
from PyQt5.QtWidgets import QApplication, QWidget

from bandscope.ui import theme
from bandscope.ui.result_workspace import ResultWorkspace
from bandscope.ui.view_grid import MAX_VIEWS
from tests.support.pages import HOME_ID, make_workspace, page_spec, reset_workspace_settings

TREE = [
    ("p1", "A 组", None, "axis_integral"),
    ("p2", "B 组", "p1", "slice_dos"),
    ("p3", "C 组", "p2", "axis_integral"),
    ("p4", "D 组", None, "axis_integral"),
]


class _ViewFixture(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        theme.apply_siui_palette()

    def setUp(self):
        reset_workspace_settings()
        self.workspace = make_workspace(TREE)
        self.workspace.resize(900, 600)
        self.workspace.show()
        self.closed_pages = []
        self.closed_views = []
        self.opened_views = []
        self.rejected = []
        self.workspace.page_closed.connect(self.closed_pages.append)
        self.workspace.view_closed.connect(self.closed_views.append)
        self.workspace.view_opened.connect(self.opened_views.append)
        self.workspace.view_open_rejected.connect(
            lambda page_id, reason: self.rejected.append((page_id, reason))
        )

    def tearDown(self):
        self.workspace.hide()
        self.workspace.deleteLater()

    def pages(self):
        return sorted(self.workspace.page_specs)

    def view_pages(self):
        return [self.workspace.views[view_id].page_id for view_id in self.workspace.view_order]


class ViewOpenTests(_ViewFixture):
    def test_bare_workspace_keeps_one_view_bound_to_the_current_page(self):
        self.assertEqual(len(self.workspace.view_order), 1)
        self.assertEqual(self.view_pages(), [self.workspace.current_page_id])

    def test_dropping_a_page_opens_a_view_without_touching_page_records(self):
        before = dict(self.workspace.page_specs)

        view_id = self.workspace.open_view_for_page("p2")

        self.assertIsNotNone(view_id)
        self.assertEqual(len(self.workspace.view_order), 2)
        self.assertEqual(self.workspace.views[view_id].page_id, "p2")
        self.assertEqual(self.workspace.active_view_id, view_id)
        self.assertEqual(self.workspace.current_page_id, "p2")
        self.assertEqual(self.workspace.page_specs, before)
        self.assertEqual(self.closed_pages, [])

    def test_dropping_an_open_page_focuses_the_existing_view(self):
        initial = self.workspace.view_order[0]
        first = self.workspace.open_view_for_page("p2")
        second = self.workspace.open_view_for_page("p3")
        count = len(self.workspace.view_order)

        again = self.workspace.open_view_for_page("p2")

        self.assertEqual(again, first)
        self.assertEqual(len(self.workspace.view_order), count)
        self.assertEqual(self.workspace.active_view_id, first)
        self.assertNotEqual(first, second)
        self.assertIn(initial, self.workspace.view_order)

    def test_the_seventh_view_is_rejected(self):
        # 追加页面用 add_page_inactive：登记但不激活，避免把活动视图重绑过去。
        for index, title in enumerate(("E 组", "F 组", "G 组")):
            self.workspace.add_page_inactive(
                page_spec(f"x{index}", title, source_page_id="p4")
            )
        for page_id in ("p1", "p2", "p3", "p4", "x0", "x1"):
            self.workspace.open_view_for_page(page_id)
        self.assertEqual(len(self.workspace.view_order), MAX_VIEWS)
        self.rejected.clear()

        self.assertIsNone(self.workspace.open_view_for_page("x2"))

        self.assertEqual(self.rejected, [("x2", "max_views")])
        self.assertEqual(len(self.workspace.view_order), MAX_VIEWS)

    def test_unknown_page_is_ignored(self):
        self.assertIsNone(self.workspace.open_view_for_page("nope"))


class ViewCloseTests(_ViewFixture):
    def test_closing_a_view_keeps_the_page_and_emits_no_page_closed(self):
        view_id = self.workspace.open_view_for_page("p2")
        before = dict(self.workspace.page_specs)

        self.assertTrue(self.workspace.close_view(view_id))

        self.assertEqual(self.workspace.page_specs, before)
        self.assertEqual(self.closed_pages, [])
        self.assertEqual(self.closed_views, [view_id])
        self.assertNotIn(view_id, self.workspace.views)
        # 页面仍可在树里点开。
        self.workspace.activate_page("p2")
        self.assertEqual(self.workspace.current_page_id, "p2")

    def test_closing_the_active_view_hands_over_to_the_previous_one(self):
        initial = self.workspace.view_order[0]
        first = self.workspace.open_view_for_page("p1")
        second = self.workspace.open_view_for_page("p2")
        third = self.workspace.open_view_for_page("p3")
        self.assertEqual(self.workspace.view_order, [initial, first, second, third])

        self.workspace.close_view(third)

        self.assertEqual(self.workspace.active_view_id, second)
        self.assertEqual(self.workspace.current_page_id, "p2")
        self.assertEqual(self.workspace.view_order, [initial, first, second])

    def test_closing_the_first_view_hands_over_to_the_next_one(self):
        initial = self.workspace.view_order[0]
        first = self.workspace.open_view_for_page("p1")
        second = self.workspace.open_view_for_page("p2")
        self.workspace.activate_view(initial)

        self.workspace.close_view(initial)

        self.assertEqual(self.workspace.active_view_id, first)
        self.assertEqual(self.workspace.current_page_id, "p1")
        self.assertEqual(self.workspace.view_order, [first, second])

    def test_closing_the_last_view_keeps_the_current_page_and_shows_empty_state(self):
        view_id = self.workspace.view_order[0]
        self.workspace.activate_page("p3")

        self.workspace.close_view(view_id)

        self.assertEqual(self.workspace.view_order, [])
        self.assertIsNone(self.workspace.active_view_id)
        self.assertEqual(self.workspace.current_page_id, "p3")
        self.assertEqual(self.pages(), ["home", "p1", "p2", "p3", "p4"])
        # 再拖入页面即可恢复。
        self.assertIsNotNone(self.workspace.open_view_for_page("p3"))
        self.assertEqual(len(self.workspace.view_order), 1)

    def test_close_current_page_is_a_no_op_without_views(self):
        self.workspace.close_view(self.workspace.view_order[0])
        self.workspace.close_current_page()
        self.assertEqual(self.workspace.view_order, [])
        self.assertEqual(self.closed_pages, [])


class ViewActivationTests(_ViewFixture):
    def test_tree_click_rebinds_the_active_view_instead_of_adding_one(self):
        self.assertEqual(len(self.workspace.view_order), 1)
        view_id = self.workspace.view_order[0]

        self.workspace.activate_page("p4")

        self.assertEqual(len(self.workspace.view_order), 1)
        self.assertEqual(self.workspace.views[view_id].page_id, "p4")
        self.assertEqual(self.workspace.active_view_id, view_id)

    def test_activating_a_view_switches_the_page(self):
        first = self.workspace.open_view_for_page("p1")
        second = self.workspace.open_view_for_page("p4")
        activated = []
        self.workspace.view_activated.connect(activated.append)

        self.workspace.activate_view(first)

        self.assertEqual(self.workspace.current_page_id, "p1")
        self.assertEqual(self.workspace.active_view_id, first)
        self.assertIn(first, activated)
        self.assertNotEqual(first, second)

    def test_activating_an_unknown_view_is_rejected(self):
        self.assertFalse(self.workspace.activate_view("nope"))
        self.assertFalse(self.workspace.close_view("nope"))
        self.assertFalse(self.workspace.swap_views("nope", self.workspace.view_order[0]))


class ViewSurfaceOrderTests(unittest.TestCase):
    """渲染面必须在页面激活之前切好。

    页面激活会同步触发宿主刷新；渲染面晚一步切，这一帧就画在上一个视图的画布上
    （新视图空白、上一个视图被换成别的页面）。
    """

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        theme.apply_siui_palette()

    def setUp(self):
        reset_workspace_settings()
        self.activated = []
        self.workspace = ResultWorkspace(
            QWidget(),
            surface_factory=lambda view_id: QWidget(),
            surface_destroyer=lambda view_id: None,
            surface_activator=self.activated.append,
        )
        self.workspace.resize(900, 600)
        self.workspace.show()
        self.workspace.set_home_page(
            page_spec(HOME_ID, "原始视图", "home", closeable=False)
        )
        for page_id, title, parent_id, kind in TREE:
            self.workspace.add_page(
                page_spec(page_id, title, kind, source_page_id=parent_id or HOME_ID)
            )
        # 页面激活那一刻「宿主正在控制的渲染面」是谁。
        self.seen = []
        self.workspace.page_activated.connect(
            lambda page_id: self.seen.append(list(self.activated))
        )

    def tearDown(self):
        self.workspace.hide()
        self.workspace.deleteLater()

    def test_dropping_a_page_switches_surfaces_before_activating_the_page(self):
        second = self.workspace.open_view_for_page("p2")

        self.assertEqual(self.seen[-1][-1], second)
        # 页面激活链路里不会再切一次。
        self.assertEqual(self.activated.count(second), 1)

    def test_activating_an_existing_view_switches_surfaces_before_the_page(self):
        first = self.workspace.open_view_for_page("p1")
        self.workspace.open_view_for_page("p2")
        self.activated.clear()
        self.seen.clear()

        self.workspace.activate_view(first)

        self.assertEqual(self.seen[-1], [first])
        self.assertEqual(self.activated, [first])

    def test_closing_the_active_view_switches_surfaces_before_the_page(self):
        self.workspace.open_view_for_page("p1")
        second = self.workspace.open_view_for_page("p2")
        self.activated.clear()
        self.seen.clear()

        self.workspace.close_view(second)

        self.assertEqual(self.seen[-1], [self.workspace.active_view_id])

    def test_tree_activation_of_an_open_view_follows_the_four_step_order(self):
        first = self.workspace.open_view_for_page("p1")
        second = self.workspace.open_view_for_page("p2")
        self.workspace.activate_view(first)
        order = []
        self.workspace._surface_activator = lambda view_id: order.append(("surfaces", view_id))
        self.workspace.view_deactivating.connect(
            lambda view_id: order.append(("deactivate", view_id))
        )
        self.workspace.page_activated.connect(
            lambda page_id: order.append(("page", page_id))
        )
        self.workspace.view_activated.connect(
            lambda view_id: order.append(("activate", view_id))
        )

        # 页面树点击 / 数字键：直接激活已经有独立视图的页面。
        self.workspace.activate_page("p2")

        self.assertEqual(
            order,
            [
                ("deactivate", first),
                ("surfaces", second),
                ("page", "p2"),
                ("activate", second),
            ],
        )
        # 只发一次聚焦通知，且这次激活伴随视图切换。
        self.assertEqual([item for item in order if item[0] == "activate"], [("activate", second)])
        self.assertTrue(self.workspace.activation_view_switched)

    def test_same_view_rebind_reports_no_view_switch(self):
        view_id = self.workspace.view_order[0]
        order = []
        self.workspace._surface_activator = lambda vid: order.append(("surfaces", vid))
        self.workspace.view_deactivating.connect(
            lambda vid: order.append(("deactivate", vid))
        )
        self.workspace.view_activated.connect(lambda vid: order.append(("activate", vid)))

        # p2 没有独立视图：同一个视图换到另一页。
        self.workspace.activate_page("p2")

        self.assertEqual(order, [])
        self.assertEqual(self.workspace.active_view_id, view_id)
        self.assertEqual(self.workspace.views[view_id].page_id, "p2")
        self.assertFalse(self.workspace.activation_view_switched)

    def test_activating_a_view_reports_a_view_switch(self):
        first = self.workspace.open_view_for_page("p1")
        self.workspace.open_view_for_page("p2")

        self.workspace.activate_view(first)

        self.assertTrue(self.workspace.activation_view_switched)

    def test_reopening_the_current_page_switches_surfaces_without_page_activation(self):
        view_id = self.workspace.view_order[0]
        self.workspace.close_view(view_id)
        self.activated.clear()

        reopened = self.workspace.open_view_for_page(self.workspace.current_page_id)

        # 页面没有重新激活：宿主不会刷新，由控制器补一次渲染。
        self.assertEqual(self.seen, [])
        self.assertEqual(self.activated, [reopened])


class ViewOrderTests(_ViewFixture):
    def test_swapping_two_views_keeps_pages_and_active_view(self):
        first = self.workspace.open_view_for_page("p1")
        second = self.workspace.open_view_for_page("p2")
        before_first = self.workspace.view_order.index(first)
        before_second = self.workspace.view_order.index(second)
        changes = []
        self.workspace.view_order_changed.connect(lambda: changes.append(True))

        self.assertTrue(self.workspace.swap_views(first, second))

        self.assertEqual(self.workspace.view_order.index(first), before_second)
        self.assertEqual(self.workspace.view_order.index(second), before_first)
        self.assertEqual(self.workspace.views[first].page_id, "p1")
        self.assertEqual(self.workspace.views[second].page_id, "p2")
        self.assertEqual(self.workspace.active_view_id, second)
        self.assertEqual(changes, [True])

    def test_swapping_a_view_with_itself_is_rejected(self):
        view_id = self.workspace.view_order[0]
        self.assertFalse(self.workspace.swap_views(view_id, view_id))


class ViewLifecycleTests(_ViewFixture):
    def test_deleting_a_page_closes_its_view(self):
        view_id = self.workspace.open_view_for_page("p2")
        self.workspace.activate_view(view_id)
        self.assertEqual(self.workspace.current_page_id, "p2")

        self.workspace.delete_page("p2")

        self.assertNotIn(view_id, self.workspace.views)
        self.assertEqual(self.closed_views, [view_id])
        self.assertEqual(self.closed_pages, ["p3", "p2"])
        # 不留悬空视图：每个视图都指向仍存在的页面，当前页也有视图。
        self.assertTrue(
            all(
                record.page_id in self.workspace.page_specs
                for record in self.workspace.views.values()
            )
        )
        self.assertIsNotNone(
            self.workspace.view_for_page(self.workspace.current_page_id)
        )

    def test_reset_to_home_closes_views_of_removed_pages(self):
        self.workspace.open_view_for_page("p1")
        self.workspace.open_view_for_page("p4")

        self.workspace.reset_to_home()

        self.assertEqual(self.pages(), [HOME_ID])
        self.assertEqual(self.view_pages(), [HOME_ID])
        self.assertEqual(self.workspace.current_page_id, HOME_ID)

    def test_installing_a_source_state_keeps_a_view_for_the_current_page(self):
        state = self.workspace.export_source_state()

        self.workspace.detach_source_state()
        self.workspace.install_source_state(state)

        self.assertEqual(self.workspace.current_page_id, state["current"])
        self.assertIsNotNone(
            self.workspace.view_for_page(self.workspace.current_page_id)
        )
        self.assertGreaterEqual(len(self.workspace.view_order), 1)

    def test_replacing_pages_keeps_a_view_for_the_new_home(self):
        home = page_spec("home2", "新主页", "home", closeable=False)

        self.workspace.replace_pages([home], home.page_id, home.page_id)

        self.assertEqual(self.view_pages(), [home.page_id])
        self.assertEqual(self.workspace.current_page_id, home.page_id)
        self.assertIsNotNone(self.workspace.view_for_page(home.page_id))

    def test_replacing_pages_announces_the_new_active_view(self):
        activated = []
        self.workspace.view_activated.connect(activated.append)
        home = page_spec("home2", "新主页", "home", closeable=False)

        self.workspace.replace_pages([home], home.page_id, home.page_id)

        # 换树期间信号是阻断的：新视图接手渲染面之后宿主必须收到一次激活通知，
        # 否则画布悬浮工具条停在失焦收起的状态。
        self.assertIsNotNone(self.workspace.active_view_id)
        self.assertEqual(activated, [self.workspace.active_view_id])

    def test_replacing_pages_stays_quiet_when_the_active_view_is_unchanged(self):
        current = self.workspace.current_page_id
        spec = self.workspace.page_specs[current]
        activated = []
        self.workspace.view_activated.connect(activated.append)

        self.workspace.replace_pages([spec], current, current)

        self.assertEqual(activated, [])

    def test_detaching_the_source_drops_its_views_but_keeps_group_views(self):
        group = self.workspace.create_group("收藏")
        copied = self.workspace.copy_page_to_group("p2", group.group_id)
        self.workspace.open_view_for_page("p1")
        self.assertIsNotNone(self.workspace.view_for_page("p1"))
        self.assertIsNotNone(self.workspace.view_for_page(copied.page_id))

        self.workspace.detach_source_state()

        self.assertIsNone(self.workspace.view_for_page("p1"))
        self.assertIsNotNone(self.workspace.view_for_page(copied.page_id))
        self.assertTrue(
            all(
                record.page_id in self.workspace.page_specs
                for record in self.workspace.views.values()
            )
        )

    def test_renaming_a_page_refreshes_the_view_title(self):
        view_id = self.workspace.open_view_for_page("p2")

        self.workspace.set_page_title("p2", "改过名的页")

        entry = self.workspace.view_grid._entries[view_id]
        self.assertEqual(entry.title, "改过名的页")

    def test_theme_change_keeps_previews(self):
        view_id = self.workspace.open_view_for_page("p2")
        pixmap = QPixmap(10, 10)
        self.workspace.set_view_snapshot(view_id, pixmap)

        self.workspace.apply_theme()

        record = self.workspace.views[view_id]
        # 预览图必须留着（切主题不能清掉用户摆好的对照画面）。
        self.assertIs(record.snapshot, pixmap)
        self.assertIs(self.workspace.view_grid._pixmaps[view_id], pixmap)

    def test_snapshot_reaches_the_grid_and_no_stale_marking_remains(self):
        view_id = self.workspace.open_view_for_page("p2")

        self.workspace.set_view_snapshot(view_id, None)

        self.assertIsNone(self.workspace.views[view_id].snapshot)
        self.assertFalse(hasattr(self.workspace.views[view_id], "stale"))
        self.assertFalse(hasattr(self.workspace.view_grid._headers[view_id], "badge"))
        self.assertFalse(hasattr(self.workspace, "mark_all_view_snapshots_stale"))

    def test_view_rebind_can_be_disabled_for_group_page_drops(self):
        view_id = self.workspace.view_order[0]
        original_page = self.workspace.views[view_id].page_id
        self.assertNotEqual(original_page, "p1")

        self.workspace.set_view_rebind_enabled(False)
        self.workspace.activate_page("p1")

        self.assertEqual(self.workspace.views[view_id].page_id, original_page)
        self.workspace.set_view_rebind_enabled(True)
        self.workspace.activate_page("p1")
        self.assertEqual(self.workspace.views[view_id].page_id, "p1")
