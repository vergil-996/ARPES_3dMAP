# -*- coding: utf-8 -*-
"""builtin.shell 第 3 阶段：状态栏、栏宽/页序持久化、设置按钮与设置分类槽位（离屏 + 合成）。"""
from __future__ import annotations

import sys
import unittest
from types import SimpleNamespace

from PyQt5.QtCore import QEvent, QPoint, QSize, Qt
from PyQt5.QtWidgets import QApplication, QLabel, QToolButton, QWidget

from bandscope.contracts.plugin import BandScopePlugin
from bandscope.contracts.services import (
    CORE_CANVAS,
    CORE_COMPUTE,
    CORE_SHELL,
    CORE_WORKSPACE,
    EXT_PAGE_TYPES,
    EXT_UI_SLOTS,
    PageRecord,
    SourceRecord,
    WorkspaceReceipt,
)
from bandscope.contracts.ui import (
    SlotContribution,
    WorkspaceContext,
)
from tests.builtin.test_shell_slots import _shell_plugin, make_harness_kernel


class _AppMixin:
    app = None

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication(sys.argv[:1])

    def tearDown(self):
        import bandscope.ui.theme as theme

        theme.set_theme("light")
        app = QApplication.instance()
        if app is not None:
            from PyQt5.QtCore import QCoreApplication, QEvent as QtEvent

            QCoreApplication.sendPostedEvents(None, QtEvent.DeferredDelete)
            app.processEvents()


class _FakeWorkspace:
    def __init__(self, pages=None):
        self.pages = list(pages or [])
        self.view = None
        self.sources = ()
        self.reorder_calls = []
        self.return_map = {}

    def active_view(self):
        return self.view

    def list_views(self):
        return tuple(self.views) if hasattr(self, "views") else (
            (self.view,) if self.view is not None else ()
        )

    def active_page(self):
        return self.pages[0] if self.pages else None

    def list_pages(self, source_id=None):
        return tuple(self.pages)

    def get_page(self, page_id):
        for page in self.pages:
            if page.page_id == str(page_id):
                return page
        return None

    def list_sources(self):
        return tuple(self.sources)

    def resolve_return_3d_page(self, page_id):
        return self.return_map.get(str(page_id))

    def reorder_page(self, dragged_page_id, reference_page_id, *, before=True):
        self.reorder_calls.append((dragged_page_id, reference_page_id, before))
        dragged = self.get_page(dragged_page_id)
        reference = self.get_page(reference_page_id)
        if dragged is None or reference is None:
            return WorkspaceReceipt(False, "page_not_found", "missing")
        pages = [page for page in self.pages if page.page_id != dragged.page_id]
        index = next(
            i for i, page in enumerate(pages) if page.page_id == reference.page_id
        )
        pages.insert(index if before else index + 1, dragged)
        self.pages = pages
        return WorkspaceReceipt(True, "ok", "reordered", page_id=dragged.page_id)


class _FakeCompute:
    def __init__(self, backend="CPU"):
        self.backend = backend

    def active_backend(self):
        return self.backend


class _FakeCanvas:
    def __init__(self, *, tool_id=None, coords=(0.5, 1.25)):
        self.tool_id = tool_id
        self.coords = coords

    def active_tool(self, view_id):
        if not self.tool_id:
            return None
        return SimpleNamespace(tool_id=self.tool_id)

    def map_2d_viewport_to_data(self, view_id, vx, vy):
        if self.coords is None:
            return None
        return self.coords


class _SubscriptionHandle:
    def __init__(self):
        self.releases = 0

    def release(self):
        self.releases += 1


class _SubscribingCanvas(_FakeCanvas):
    """经 subscribe_refresh_status 契约暴露状态回调的画布替身。"""

    def __init__(self):
        super().__init__()
        self.calls = []
        self.handle = _SubscriptionHandle()

    def subscribe_refresh_status(self, view_id, on_status, on_failed=None):
        self.calls.append((str(view_id), on_status, on_failed))
        return self.handle


class _PageType:
    def __init__(self, page_kind, surface_kind):
        self.page_kind = page_kind
        self.display_name = page_kind
        self.requires_source = True
        self.can_duplicate = True
        self.surface_kind = surface_kind


class _EnvironmentPlugin(BandScopePlugin):
    def __init__(self, services=None, page_types=(), slot_contributions=()):
        self.services = dict(services or {})
        self.page_types = tuple(page_types)
        self.slot_contributions = tuple(slot_contributions)
        self.ctx = None

    def activate(self, ctx):
        self.ctx = ctx
        for service_id, service in self.services.items():
            ctx.register_service(service_id, service, version="2.0")
        for page_type in self.page_types:
            ctx.contribute(EXT_PAGE_TYPES, page_type)
        for item in self.slot_contributions:
            ctx.contribute(EXT_UI_SLOTS, item)

    def deactivate(self):
        pass


def _make_page(page_id, title, *, source_id="s1", params=None):
    return PageRecord(
        page_id=page_id,
        source_id=source_id,
        parent_page_id=None,
        page_kind="demo:curve",
        owner_plugin_id="demo.owner",
        title=title,
        provenance={"params": dict(params or {})},
    )


def _make_source(shape=(150, 150, 200, 25), dims=("kx", "ky", "E", "T")):
    return SourceRecord(
        source_id="s1",
        display_name="WSe2",
        file_path=None,
        shape=tuple(shape),
        dims=tuple(dims),
        is_active=True,
        data_generation=1,
    )


class _StatusCase(_AppMixin, unittest.TestCase):
    def setUp(self):
        self.kernel = make_harness_kernel()
        self.shell_instance = self.kernel.activate(
            _shell_plugin(), plugin_id="builtin.shell", version="2.0.0"
        )
        self.shell = self.kernel.service(CORE_SHELL)

    def tearDown(self):
        try:
            self.kernel.shutdown()
        except Exception:
            pass
        app = QApplication.instance()
        if app is not None:
            app.processEvents()
        super().tearDown()

    def ensure_window(self):
        window = self.shell._ensure_window_raw()
        window.show()
        self.app.processEvents()
        return window


class StatusBarTests(_StatusCase):
    def setUp(self):
        super().setUp()
        self.page = _make_page(
            "p1",
            "我的曲线页",
            params={"time_interval": {"locked": True, "center": 1.0, "length": 0.0}},
        )
        self.return_page = PageRecord(
            page_id="home-p",
            source_id="s1",
            parent_page_id=None,
            page_kind="demo:3d",
            owner_plugin_id="demo.owner",
            title="三维来源",
            provenance={"params": {}},
        )
        self.workspace = _FakeWorkspace([self.page, self.return_page])
        self.view = SimpleNamespace(
            view_id="v1",
            page_id="p1",
            source_id="s1",
            view_state=SimpleNamespace(value="bound"),
            is_focused=True,
        )
        self.workspace.view = self.view
        self.workspace.views = [
            self.view,
            SimpleNamespace(view_id="v2", page_id="p2", source_id="s1", view_state=SimpleNamespace(value="bound")),
        ]
        self.workspace.sources = (_make_source(),)
        self.workspace.return_map = {"p1": "home-p"}
        self.compute = _FakeCompute("CPU")
        self.canvas = _FakeCanvas(tool_id="builtin.crop_selection:selection")
        self.kernel.activate(
            _EnvironmentPlugin(
                {
                    CORE_WORKSPACE: self.workspace,
                    CORE_COMPUTE: self.compute,
                    CORE_CANVAS: self.canvas,
                },
                page_types=[_PageType("demo:curve", "2d"), _PageType("demo:3d", "3d")],
            ),
            plugin_id="probe.env",
            version="1.0.0",
        )
        self.window = self.ensure_window()
        self.shell.refresh_slots()
        self.app.processEvents()

    def test_status_bar_fields_and_workspace_context_extensions(self):
        window = self.window
        self.assertEqual(window.status_page_label.text(), "我的曲线页")
        self.assertEqual(window.status_lock_label.text(), "● 区间已锁定")
        self.assertEqual(window.status_state_label.text(), "● 就绪")
        info = window.status_info_label.text()
        self.assertIn("数据源: WSe2", info)
        self.assertIn("150×150×200×25", info)
        self.assertIn("CPU计算", info)

        ctx = self.shell.workspace_context()
        self.assertEqual(ctx.view_kind, "2d")
        self.assertEqual(ctx.view_count, 2)
        self.assertEqual(ctx.scan_frames, 25)
        self.assertTrue(ctx.page_params["time_interval"]["locked"])
        self.assertEqual(ctx.active_tool_ids, ("builtin.crop_selection:selection",))
        self.assertEqual(ctx.return_3d_page_id, "home-p")

        # 渲染阶段四态：预览 / 计算中 / 就绪 / 计算失败。
        for phase, text in (
            ("preview", "● 预览"),
            ("computing", "● 计算中"),
            ("complete", "● 就绪"),
            ("failed", "● 计算失败"),
        ):
            self.shell.set_render_status(phase)
            self.app.processEvents()
            self.assertEqual(self.window.status_state_label.text(), text)
            self.assertEqual(self.shell.status_snapshot()["state_phase"], phase)

        # 后端切换事件触发状态栏更新。
        self.compute.backend = "CUDA"
        self.shell._on_status_event({"backend": "CUDA"})
        self.app.processEvents()
        self.assertIn("CUDA计算", window.status_info_label.text())

        # 解锁页面：锁定灯回到未锁定。
        self.workspace.pages = [_make_page("p1", "我的曲线页", params={})]
        self.shell.refresh_slots()
        self.app.processEvents()
        self.assertEqual(window.status_lock_label.text(), "● 区间未锁定")

        # 无活动视图（未加载数据）空态。
        self.workspace.view = None
        self.workspace.sources = ()
        self.shell.refresh_slots()
        self.app.processEvents()
        self.assertEqual(window.status_page_label.text(), "未加载数据")
        self.assertEqual(window.status_info_label.text(), "")

    def test_cursor_coordinates_from_2d_canvas_motion(self):
        window = self.window
        self.shell.set_workspace_context(
            WorkspaceContext(view_kind="2d", view_id="v1", has_source=True)
        )
        controller = window.shortcut_controller
        self.assertIsNotNone(controller)
        canvas_widget = QWidget(window)
        canvas_widget.mpl_connect = lambda *_args, **_kwargs: 0
        event = SimpleNamespace(pos=lambda: QPoint(120, 80))
        controller._last_cursor_status_ts = 0.0
        controller._handle_cursor_motion(canvas_widget, event)
        self.assertEqual(window.status_cursor_label.text(), "光标: x=0.500, y=1.250")

        # 100ms 节流：紧邻的第二次移动不刷新。
        self.canvas.coords = (1.0, 2.0)
        controller._handle_cursor_motion(canvas_widget, event)
        self.assertEqual(window.status_cursor_label.text(), "光标: x=0.500, y=1.250")
        controller._last_cursor_status_ts = 0.0
        controller._handle_cursor_motion(canvas_widget, event)
        self.assertEqual(window.status_cursor_label.text(), "光标: x=1.000, y=2.000")

        # 离开坐标轴（映射为 None）清空坐标。
        self.canvas.coords = None
        controller._last_cursor_status_ts = 0.0
        controller._handle_cursor_motion(canvas_widget, event)
        self.assertEqual(window.status_cursor_label.text(), "")

        # 非 2D 上下文不上报坐标。
        self.shell.set_workspace_context(
            WorkspaceContext(view_kind="3d", view_id="v1", has_source=True)
        )
        self.canvas.coords = (0.5, 1.25)
        controller._last_cursor_status_ts = 0.0
        controller._handle_cursor_motion(canvas_widget, event)
        self.assertEqual(window.status_cursor_label.text(), "")
        self.shell.set_workspace_context(None)
        canvas_widget.deleteLater()
        self.app.processEvents()


class StatusMonitorSubscriptionTests(_StatusCase):
    def setUp(self):
        super().setUp()
        self.page = _make_page("p-mon", "监视页")
        self.workspace = _FakeWorkspace([self.page])
        self.view = SimpleNamespace(
            view_id="v-mon",
            page_id="p-mon",
            source_id="s1",
            view_state=SimpleNamespace(value="bound"),
            is_focused=True,
        )
        self.workspace.view = self.view
        self.workspace.views = [self.view]
        self.canvas = _SubscribingCanvas()
        self.kernel.activate(
            _EnvironmentPlugin({CORE_WORKSPACE: self.workspace, CORE_CANVAS: self.canvas}),
            plugin_id="probe.status.monitor",
            version="1.0.0",
        )
        self.window = self.ensure_window()
        self.app.processEvents()

    def test_status_monitor_subscribes_via_contract_and_releases_on_shutdown(self):
        self.shell.status_snapshot()
        self.assertEqual(len(self.canvas.calls), 1)
        view_id, on_status, on_failed = self.canvas.calls[0]
        self.assertEqual(view_id, "v-mon")
        self.assertTrue(callable(on_status))
        self.assertTrue(callable(on_failed))

        on_status("preview", "")
        self.assertEqual(self.shell.status_snapshot()["state_phase"], "preview")
        on_status("computing", "")
        self.assertEqual(self.shell.status_snapshot()["state_phase"], "computing")
        on_failed(object(), "渲染失败")
        self.assertEqual(self.shell.status_snapshot()["state_phase"], "failed")
        # 重复读取上下文不得重复订阅。
        self.assertEqual(len(self.canvas.calls), 1)
        self.assertEqual(self.canvas.handle.releases, 0)

        self.shell.shutdown()
        self.assertEqual(self.canvas.handle.releases, 1)

    def test_status_monitor_resets_stale_computing_and_releases_on_view_switch(self):
        self.shell.status_snapshot()
        old_view_id, old_on_status, _old_on_failed = self.canvas.calls[0]
        self.assertEqual(old_view_id, "v-mon")
        old_on_status("computing", "")
        self.assertEqual(self.shell.status_snapshot()["state_phase"], "computing")

        # 切换到新视图：释放旧订阅、复位遗留 computing，且旧回调不再污染新视图。
        new_view = SimpleNamespace(
            view_id="v-other",
            page_id="p-mon",
            source_id="s1",
            view_state=SimpleNamespace(value="bound"),
            is_focused=True,
        )
        self.workspace.view = new_view
        self.workspace.views = [new_view]
        snapshot = self.shell.status_snapshot()
        self.assertEqual(snapshot["state_phase"], "complete")
        self.assertEqual(self.canvas.handle.releases, 1)
        self.assertEqual(len(self.canvas.calls), 2)
        self.assertEqual(self.canvas.calls[1][0], "v-other")

        old_on_status("computing", "")
        self.assertEqual(self.shell.status_snapshot()["state_phase"], "complete")

        # 关闭所有视图：释放当前订阅并复位状态。
        _new_vid, new_on_status, _new_on_failed = self.canvas.calls[1]
        new_on_status("computing", "")
        self.assertEqual(self.shell.status_snapshot()["state_phase"], "computing")
        self.workspace.view = None
        self.workspace.views = []
        self.assertEqual(self.shell.status_snapshot()["state_phase"], "complete")
        self.assertEqual(self.canvas.handle.releases, 2)


class SplitterPersistenceTests(_StatusCase):
    def test_splitter_sizes_persist_and_restore_with_1x_right_limits(self):
        store = self.shell_instance.context.settings_store()
        store.set("main_splitter_sizes", [500, 800, 999])
        window = self.ensure_window()
        window.resize(2000, 900)
        window._restore_splitter_sizes()
        self.app.processEvents()
        sizes = window.main_splitter.sizes()
        self.assertEqual(len(sizes), 3)
        self.assertEqual(sizes[2], 420)  # 右栏上限对齐 1.x 420
        self.assertEqual(sizes[0], 500)
        self.assertGreaterEqual(sizes[1], 800)

        window.main_splitter.setSizes([300, 900, 380])
        self.app.processEvents()
        expected = [int(value) for value in window.main_splitter.sizes()]
        window._save_splitter_sizes()
        self.assertEqual(store.get("main_splitter_sizes"), expected)
        self.assertLessEqual(int(expected[2]), 420)

        # 拖动后 400ms 去抖保存定时器启动。
        window._on_splitter_moved()
        self.assertTrue(window._splitter_save_timer.isActive())
        window._splitter_save_timer.stop()

    def test_page_order_persisted_and_restored_via_shell_settings(self):
        pages = [
            _make_page("p1", "页 1"),
            _make_page("p2", "页 2"),
            _make_page("p3", "页 3"),
        ]
        workspace = _FakeWorkspace(pages)
        self.kernel.activate(
            _EnvironmentPlugin({CORE_WORKSPACE: workspace}),
            plugin_id="probe.workspace",
            version="1.0.0",
        )
        store = self.shell_instance.context.settings_store()
        store.set("result_workspace/tab_order", ["p2", "p1", "p3"])
        self.shell._sync_page_order()
        self.assertEqual([page.page_id for page in workspace.pages], ["p2", "p1", "p3"])
        self.assertEqual(store.get("result_workspace/tab_order"), ["p2", "p1", "p3"])

        # 用户重排后（同一页面集合）只持久化新顺序，不再回滚为存档顺序。
        workspace.pages = [
            _make_page("p3", "页 3"),
            _make_page("p2", "页 2"),
            _make_page("p1", "页 1"),
        ]
        self.shell._sync_page_order()
        self.assertEqual(
            store.get("result_workspace/tab_order"), ["p3", "p2", "p1"]
        )

        # 新增页面追加到已有顺序之后并更新持久化。
        workspace.pages = workspace.pages + [_make_page("p4", "页 4")]
        self.shell._sync_page_order()
        self.assertEqual(
            store.get("result_workspace/tab_order"), ["p3", "p2", "p1", "p4"]
        )


class SettingsButtonAndCategoryTests(_StatusCase):
    def test_settings_button_raised_style_applies_and_survives_theme(self):
        window = self.ensure_window()
        cell = window.anchor_cell("top_toolbar.right", "anchor:tb.settings")
        buttons = cell.findChildren(QToolButton)
        self.assertTrue(buttons)
        button = buttons[0]
        self.assertEqual(button.size(), QSize(28, 26))
        self.assertTrue(button.property("raisedButton"))
        self.assertTrue(button.property("fluentIconRelief"))
        style = button.styleSheet()
        self.assertIn("qlineargradient", style)
        self.assertIn('QToolButton[raisedButton="true"]', style)
        self.assertEqual(button.iconSize(), QSize(18, 18))

        import bandscope.ui.theme as theme

        theme.set_theme("dark")
        self.app.processEvents()
        self.assertIn("qlineargradient", button.styleSheet())
        self.assertTrue(button.property("fluentIconRelief"))

    def test_settings_categories_slot_consumed_by_real_dialog(self):
        def factory(parent, _ctx):
            label = QLabel("探针设置分类", parent)
            label.setObjectName("ProbeSettingsCategory")
            return label

        self.kernel.activate(
            _EnvironmentPlugin(
                slot_contributions=(
                    SlotContribution(
                        item_id="anchor:settings.general",
                        slot_id="settings.categories",
                        widget_factory=factory,
                    ),
                )
            ),
            plugin_id="probe.categories",
            version="1.0.0",
        )
        dialog = self.shell._open_settings_dialog()
        self.app.processEvents()
        self.assertTrue(dialog.isVisible())
        self.assertIsNotNone(dialog.category_slot_host)
        labels = [
            label.text()
            for label in dialog.category_slot_host.findChildren(QLabel)
        ]
        self.assertIn("探针设置分类", labels)
        probe_label = dialog.findChild(QLabel, "ProbeSettingsCategory")
        self.assertIsNotNone(probe_label)
        self.assertFalse(probe_label.isHidden())
        dialog.close()
        self.app.processEvents()


if __name__ == "__main__":
    unittest.main()
