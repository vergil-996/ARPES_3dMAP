# -*- coding: utf-8 -*-
"""视图控制器：点选激活、拖入建视图、分组页切源、快照、上限提示。

宿主用假对象顶替：不碰真实窗口、不需要 OpenGL，快照由注入的提供器给出。
"""
import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtGui import QPixmap
from PyQt5.QtWidgets import QApplication

from bandscope.app.view_integration import MAX_VIEWS_MESSAGE, ViewWorkspaceController
from bandscope.ui import theme
from bandscope.ui.view_grid import MAX_VIEWS
from tests.support.pages import make_workspace, page_spec, reset_workspace_settings

TREE = [
    ("p1", "A 组", None, "axis_integral"),
    ("p2", "B 组", "p1", "slice_dos"),
    ("p3", "C 组", "p2", "axis_integral"),
    ("p4", "D 组", None, "axis_integral"),
]


class _Host:
    """只提供控制器用到的宿主接口。"""

    def __init__(self, workspace):
        self.left_workspace = workspace
        self.left_display_stack = None
        self.plotter = None
        self._render_exact_ready = True
        self.messages = []
        self.layout_refreshes = 0
        self.switched = []
        self.refreshes = 0

    def _show_message(self, title, text, icon=None):
        self.messages.append((title, text))

    def global_refresh(self):
        self.refreshes += 1

    def _on_canvas_layout_changed(self):
        self.layout_refreshes += 1

    def _on_group_page_activation_requested(self, page_id):
        self.switched.append(page_id)
        self.left_workspace.activate_page(page_id)


class _ControllerFixture(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        theme.apply_siui_palette()

    def setUp(self):
        reset_workspace_settings()
        self.workspace = make_workspace(TREE)
        self.workspace.resize(900, 600)
        self.workspace.show()
        self.host = _Host(self.workspace)
        self.pixmap = QPixmap(20, 10)
        self.controller = ViewWorkspaceController(
            self.host, self.workspace, snapshot_provider=lambda: self.pixmap
        )

    def tearDown(self):
        # 轮询定时器挂在网格上，先停掉再销毁工作区。
        self.controller.shutdown()
        self.workspace.hide()
        self.workspace.deleteLater()


class ControllerDropTests(_ControllerFixture):
    def test_dropping_a_source_page_opens_a_view_and_snapshots_the_previous_one(self):
        previous = self.workspace.active_view_id

        self.controller.on_page_drop_requested("p2")

        self.assertEqual(len(self.workspace.view_order), 2)
        self.assertEqual(self.workspace.views[previous].snapshot, self.pixmap)
        self.assertEqual(self.workspace.current_page_id, "p2")
        self.assertEqual(self.host.layout_refreshes, 1)

    def test_dropping_an_unknown_page_is_ignored(self):
        before = list(self.workspace.view_order)

        self.controller.on_page_drop_requested("nope")

        self.assertEqual(self.workspace.view_order, before)

    def test_group_page_drop_switches_source_then_opens_a_new_view(self):
        group = self.workspace.create_group("收藏")
        copied = self.workspace.copy_page_to_group("p2", group.group_id)
        # 副本刚建时占着活动视图；先切回别的页面，让副本没有视图。
        self.workspace.activate_page("p1")
        self.assertIsNone(self.workspace.view_for_page(copied.page_id))

        self.controller.on_page_drop_requested(copied.page_id)

        self.assertEqual(self.host.switched, [copied.page_id])
        self.assertEqual(len(self.workspace.view_order), 2)
        self.assertIsNotNone(self.workspace.view_for_page(copied.page_id))
        # 切源期间没有把活动视图重绑过去：p1 仍留在原来的视图里。
        self.assertIsNotNone(self.workspace.view_for_page("p1"))
        self.assertTrue(self.workspace._view_rebind_enabled)

    def test_rejection_at_the_limit_notifies_the_host(self):
        for index, title in enumerate(("E 组", "F 组", "G 组")):
            self.workspace.add_page_inactive(
                page_spec(f"x{index}", title, source_page_id="p4")
            )
        for page_id in ("p1", "p2", "p3", "p4", "x0", "x1"):
            self.workspace.open_view_for_page(page_id)
        self.assertEqual(len(self.workspace.view_order), MAX_VIEWS)

        self.controller.on_page_drop_requested("x2")

        self.assertEqual(len(self.host.messages), 1)
        title, text = self.host.messages[0]
        self.assertEqual(title, "无法新增视图")
        self.assertIn(MAX_VIEWS_MESSAGE, text)
        self.assertIn("关闭一个视图", text)
        self.assertEqual(len(self.workspace.view_order), MAX_VIEWS)


class ControllerRenderTests(_ControllerFixture):
    """宿主只在页面激活时刷新；视图换了而页面没换时由控制器补一次渲染。"""

    def test_dropping_the_current_page_without_views_asks_the_host_to_render(self):
        current = self.workspace.current_page_id
        self.workspace.close_view(self.workspace.view_order[0])

        self.controller.on_page_drop_requested(current)

        self.assertEqual(len(self.workspace.view_order), 1)
        self.assertEqual(self.host.refreshes, 1)

    def test_dropping_another_page_relies_on_page_activation(self):
        self.controller.on_page_drop_requested("p2")

        self.assertEqual(len(self.workspace.view_order), 2)
        self.assertEqual(self.host.refreshes, 0)

    def test_dropping_a_group_page_asks_the_host_to_render_the_new_view(self):
        group = self.workspace.create_group("收藏")
        copied = self.workspace.copy_page_to_group("p2", group.group_id)
        self.workspace.activate_page("p1")
        self.host.refreshes = 0

        self.controller.on_page_drop_requested(copied.page_id)

        # 切源已经把页面激活过一遍（渲染落在旧视图上），新视图的渲染面是空的。
        self.assertEqual(self.host.refreshes, 1)

    def test_clicking_the_active_view_never_requests_a_render(self):
        active = self.workspace.active_view_id

        self.controller.on_view_clicked(active)

        self.assertEqual(self.host.refreshes, 0)


class ControllerClickTests(_ControllerFixture):
    def test_clicking_another_view_snapshots_the_previous_and_activates(self):
        first = self.workspace.view_order[0]
        second = self.workspace.open_view_for_page("p1")
        self.workspace.views[first].snapshot = None

        self.controller.on_view_clicked(first)

        self.assertEqual(self.workspace.active_view_id, first)
        self.assertEqual(self.workspace.views[second].snapshot, self.pixmap)
        self.assertEqual(self.workspace.current_page_id, self.workspace.views[first].page_id)
        self.assertGreaterEqual(self.host.layout_refreshes, 1)

    def test_clicking_an_unknown_view_changes_nothing(self):
        before = self.workspace.active_view_id

        self.controller.on_view_clicked("nope")

        self.assertEqual(self.workspace.active_view_id, before)

    def test_page_closed_drops_the_view_of_that_page(self):
        view_id = self.workspace.open_view_for_page("p2")

        self.workspace.page_closed.emit("p2")

        self.assertNotIn(view_id, self.workspace.views)
        self.assertEqual(self.workspace.view_for_page("p2"), None)


class ControllerBulkRefreshTests(_ControllerFixture):
    """批量重渲染被用户交互 / 关闭打断：立刻中止，之后不再抢回焦点。"""

    def _start_queue(self):
        self.workspace.open_view_for_page("p2")
        self.host._render_exact_ready = False
        self.workspace.source_tree_changed.emit()
        self.assertTrue(self.controller._refreshing)
        self.assertTrue(self.host.__dict__["_view_bulk_refresh"])
        self.assertTrue(self.controller._refresh_timer.isActive())
        return self.workspace.active_view_id

    def test_clicking_a_view_cancels_the_queue_and_never_steals_focus_back(self):
        queued = self._start_queue()
        other = next(view_id for view_id in self.workspace.view_order if view_id != queued)

        self.controller.on_view_clicked(other)

        self.assertFalse(self.controller._refreshing)
        self.assertFalse(self.host.__dict__["_view_bulk_refresh"])
        self.assertEqual(self.controller._refresh_queue, [])
        self.assertIsNone(self.controller._refresh_restore)
        self.assertFalse(self.controller._refresh_timer.isActive())
        self.assertEqual(self.workspace.active_view_id, other)

        # 排队的定时回调不会再把焦点切回队列视图或旧的恢复目标。
        self.host._render_exact_ready = True
        self.controller._poll_refresh()
        self.assertEqual(self.workspace.active_view_id, other)

    def test_dropping_a_page_cancels_the_queue(self):
        self._start_queue()

        self.controller.on_page_drop_requested("p3")

        self.assertFalse(self.controller._refreshing)
        self.assertFalse(self.host.__dict__["_view_bulk_refresh"])
        self.assertIsNone(self.controller._refresh_restore)
        self.assertEqual(self.workspace.current_page_id, "p3")

    def test_shutdown_stops_both_timers_and_resets_the_bulk_state(self):
        self._start_queue()

        self.controller.shutdown()

        self.assertFalse(self.controller._cover_timer.isActive())
        self.assertFalse(self.controller._refresh_timer.isActive())
        self.assertFalse(self.controller._refreshing)
        self.assertFalse(self.host.__dict__["_view_bulk_refresh"])
        self.assertEqual(self.controller._refresh_queue, [])


class ControllerSnapshotTests(_ControllerFixture):
    def test_snapshot_is_captured_while_an_exact_frame_is_pending(self):
        view_id = self.workspace.active_view_id
        self.host._render_exact_ready = False

        self.controller.capture_snapshot(view_id)

        record = self.workspace.views[view_id]
        self.assertEqual(record.snapshot, self.pixmap)

    def test_snapshot_failure_never_raises_and_leaves_no_snapshot(self):
        view_id = self.workspace.active_view_id

        def boom():
            raise RuntimeError("没有可用的 OpenGL")

        self.controller.snapshot_provider = boom
        self.controller.capture_snapshot(view_id)

        record = self.workspace.views[view_id]
        self.assertIsNone(record.snapshot)
        self.assertFalse(hasattr(self.controller, "mark_snapshots_stale"))

    def test_source_tree_change_re_renders_every_view(self):
        self.workspace.open_view_for_page("p2")
        active = self.workspace.active_view_id
        visited = []
        original = self.workspace.activate_view

        def spy(view_id):
            visited.append(view_id)
            return original(view_id)

        self.workspace.activate_view = spy
        self.workspace.source_tree_changed.emit()

        # 逐个激活非活动视图，最后回到原来的活动视图。
        self.assertEqual(set(visited), set(self.workspace.view_order))
        self.assertEqual(visited[-1], active)
        self.assertEqual(self.workspace.active_view_id, active)

    def test_stage_waits_for_the_host_render_and_is_revealed_afterwards(self):
        self.host._render_exact_ready = False
        self.workspace.open_view_for_page("p2")
        grid = self.workspace.view_grid
        stage = grid.stage

        # 切换后实时画布立刻收起；宿主还没渲染完，不能放回新格。
        self.assertTrue(grid._pending)
        self.assertFalse(stage.isVisible())
        self.controller._poll_cover()
        self.assertTrue(grid._pending)
        self.assertTrue(self.controller._cover_timer.isActive())

        self.host._render_exact_ready = True
        self.controller._poll_cover()

        self.assertFalse(self.controller._cover_timer.isActive())
        self.assertFalse(grid._pending)
        self.assertTrue(stage.isVisible())

    def test_snapshot_of_an_unknown_view_is_ignored(self):
        self.controller.capture_snapshot("nope")
