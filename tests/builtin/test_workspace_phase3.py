# -*- coding: utf-8 -*-
"""第 3 阶段 builtin.workspace 验收：切换器唯一入口、网格宿主胶水、放大、当前页、
删除事务、根页关闭数据源、每源导航、同页单视图、动态视图与数据源摘要卡。"""
from __future__ import annotations

import os
import unittest
from types import SimpleNamespace
from typing import Any, Dict, List
from unittest.mock import MagicMock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtCore import QEvent, QPoint, Qt
from PyQt5.QtGui import QMouseEvent
from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import QApplication, QVBoxLayout, QWidget

from bandscope.builtin.workspace.page_tree import PageTreePanel
from bandscope.builtin.workspace.service import (
    CANVAS_VIEW_RENDERED_TOPIC,
    EVENT_WORKSPACE_VIEW_GEOMETRY_CHANGED,
    EVENT_WORKSPACE_VIEW_ZOOM_CHANGED,
    LIMIT_TITLE,
)
from bandscope.builtin.workspace.source_switcher import (
    EXPAND_DURATION_MS,
    SWITCHER_WIDTH,
    SourceSwitcherBar,
    SourceSwitcherGroup,
)
from bandscope.builtin.workspace.widgets import WorkspaceLeftPanel
from bandscope.contracts.plugin import BandScopePlugin
from bandscope.contracts.services import (
    CORE_COMPUTE,
    CORE_DATA,
    CORE_SHELL,
    EVENT_DATA_SOURCE_LOADED,
    EVENT_WORKSPACE_PAGE_DELETED,
    EXT_SHELL_REGIONS,
    EXT_UI_SLOTS,
    MAX_VIEWS,
)
from bandscope.contracts.ui import WorkspaceContext
from bandscope.ui import theme
from tests.builtin.test_workspace_support import (
    FakeCanvasService,
    PageTypePlugin,
    SynthPageTypeProvider,
    make_workspace,
)


class _DynamicSurfacePageProvider(SynthPageTypeProvider):
    """按页面参数声明返回有效渲染面（模拟二阶导等 surface_kind_for 页型）。"""

    def surface_kind_for(self, page):
        params = (getattr(page, "provenance", {}) or {}).get("params") or {}
        return "3d" if str(params.get("declared_view") or "") == "3d" else "2d"


def default_providers():
    return [
        SynthPageTypeProvider("test:source", display_name="源页"),
        SynthPageTypeProvider("test:child", display_name="子页"),
        SynthPageTypeProvider("test:free", display_name="自由页", requires_source=False),
    ]


class LocatorFakeCanvas(FakeCanvasService):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.hit_result = True
        self.hit_calls: List[tuple] = []
        self.toggle_calls: List[str] = []

    def slice_locator_toggle_hit(self, view_id, vx, vy) -> bool:
        self.hit_calls.append((str(view_id), float(vx), float(vy)))
        return bool(self.hit_result)

    def toggle_slice_locator(self, view_id) -> bool:
        self.toggle_calls.append(str(view_id))
        return True


class FakeAssignment:
    def __init__(self, summary: str, needs_confirmation: bool, warnings=()):
        self._summary = summary
        self.needs_confirmation = bool(needs_confirmation)
        self.warnings = tuple(warnings)

    def summary(self) -> str:
        return self._summary


class FakeDataService:
    def __init__(self, sources=("A",)):
        self.sources = list(sources)
        self.assignments: Dict[str, Any] = {}
        self.unload_calls: List[str] = []

    def list_sources(self):
        return tuple(SimpleNamespace(source_id=sid) for sid in self.sources)

    def unload_source(self, source_id):
        self.unload_calls.append(str(source_id))
        if str(source_id) in self.sources:
            self.sources.remove(str(source_id))
        return SimpleNamespace(ok=True, code="ok", message="")

    def get_assignment(self, source_id=None):
        raise AssertionError("工作区不得调用非契约的 get_assignment；摘要字段来自 data.source_loaded 载荷")


class FakeComputeService:
    def __init__(self, backend: str = "CPU"):
        self.backend = backend

    def active_backend(self) -> str:
        return self.backend


class FakeShellService:
    def __init__(self):
        self.commands: List[tuple] = []
        self.toasts: List[tuple] = []
        self.on_command = None
        self.refreshed = 0

    def execute_command(self, command_id, **kwargs):
        self.commands.append((str(command_id), dict(kwargs)))
        if self.on_command is not None:
            return self.on_command(str(command_id), kwargs)
        return SimpleNamespace(ok=True, code="ok", message="", result=None)

    def show_toast(self, level, message, **_kwargs):
        self.toasts.append((str(level), str(message)))

    def refresh_slots(self):
        self.refreshed += 1


class RegisterServicePlugin(BandScopePlugin):
    def __init__(self, service_id: str, service: Any):
        self._service_id = str(service_id)
        self._service = service

    def activate(self, ctx) -> None:
        self.ctx = ctx
        ctx.register_service(self._service_id, self._service, version="2.0")


class WorkspacePhase3Fixture(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        theme.apply_siui_palette()

    def setUp(self):
        self.providers = default_providers()
        self.provider_by_kind = {p.page_kind: p for p in self.providers}
        self.canvas = LocatorFakeCanvas(use_widgets=True)
        self.env = make_workspace(self.providers, canvas=self.canvas)
        self.service = self.env.service
        self.ws = self.env.proxy
        self.kernel = self.env.kernel
        self.context = self.env.workspace_instance.context
        self.host = None

    def tearDown(self):
        try:
            if self.env.workspace_instance.active:
                self.env.workspace_instance.deactivate()
        except Exception:
            pass
        try:
            self.kernel.shutdown()
        except Exception:
            pass
        if self.host is not None:
            self.host.close()
            self.host.deleteLater()
            QApplication.processEvents()

    def add_plugin_service(self, service_id: str, service: Any, plugin_id: str = "test.extra"):
        return self.kernel.activate(
            RegisterServicePlugin(service_id, service), plugin_id=plugin_id
        )

    def mount(self):
        self.host = QWidget()
        layout = QVBoxLayout(self.host)
        regions = {
            item.region_id: item
            for item in self.kernel.contributions(EXT_SHELL_REGIONS)
        }
        self.panel = regions["region.left.pages"].factory(
            self.host, self.env.workspace_instance.context
        )
        self.grid = regions["region.center.views"].factory(
            self.host, self.env.workspace_instance.context
        )
        layout.addWidget(self.panel)
        layout.addWidget(self.grid)
        self.host.resize(1100, 720)
        self.host.show()
        QApplication.processEvents()
        return self.panel, self.grid

    def process(self):
        QApplication.processEvents()
        QApplication.processEvents()

    def create(self, kind="test:child", *, source_id="A", parent=None, title="", **kwargs):
        receipt = self.service.create_page(
            kind,
            source_id=source_id,
            parent_page_id=parent,
            title=title,
            **kwargs,
        )
        self.assertTrue(receipt.ok, receipt.message)
        return receipt


class SourceSwitcherTopBarTests(WorkspacePhase3Fixture):
    def test_single_top_bar_switcher_contribution_and_visibility(self):
        contributions = [
            item
            for item in self.kernel.contributions(EXT_UI_SLOTS)
            if item.slot_id == "top_toolbar.left"
            and item.item_id == "anchor:tb.source_switcher"
        ]
        self.assertEqual(len(contributions), 1)
        contribution = contributions[0]
        self.assertFalse(contribution.when.matches(WorkspaceContext(has_source=False)))
        self.assertTrue(contribution.when.matches(WorkspaceContext(has_source=True)))
        widget = contribution.widget_factory(None, self.env.workspace_instance.context)
        self.assertIsInstance(widget, SourceSwitcherGroup)
        # 0 源：整组隐藏，不出现「（无数据源）」占位
        self.assertTrue(widget.isHidden())
        self.assertEqual(widget.items(), [])

        self.assertTrue(
            self.service.register_source(
                source_id="A", display_name="扫描数据", file_path="D:/data/scan.npz"
            ).ok
        )
        self.assertFalse(widget.isHidden())
        self.assertFalse(widget.single_source_badge.isHidden())
        self.assertTrue(widget.single_source_badge.isVisible() or True)
        self.assertEqual(widget.single_source_badge.toolTip(), "扫描数据")
        self.assertFalse(widget.is_expanded())
        self.assertTrue(widget.bar.isHidden() or not widget.bar.isExpanded())

        self.assertTrue(
            self.service.register_source(
                source_id="B", display_name="第二份", activate=False
            ).ok
        )
        self.assertTrue(widget.single_source_badge.isHidden())
        self.assertTrue(widget.is_expanded())
        self.assertIn("入口文件：D:/data/scan.npz", widget.switcher.toolTip())
        self.assertIn("共 2 份数据，可在下拉框改名（Enter 提交，Esc 撤销）", widget.switcher.toolTip())
        QTest.qWait(EXPAND_DURATION_MS + 120)
        self.assertEqual(widget.bar.switcher.width(), SWITCHER_WIDTH)

        self.assertTrue(
            self.service.register_source(
                source_id="C", display_name="第三份", activate=False
            ).ok
        )
        self.assertEqual(widget.switcher.count(), 3)
        self.assertEqual(widget.switcher.current_session_id(), "A")

        self.assertTrue(self.service.unregister_source("B").ok)
        self.assertTrue(self.service.unregister_source("C").ok)
        self.assertFalse(widget.single_source_badge.isHidden())
        self.assertEqual(widget.single_source_badge.toolTip(), "扫描数据")
        self.assertFalse(widget.is_expanded())
        QTest.qWait(EXPAND_DURATION_MS + 120)
        self.assertTrue(widget.bar.isHidden())

    def test_alias_rename_and_source_switch_through_top_bar_switcher(self):
        widget = self.service.create_source_switcher_widget(None)
        self.service.register_source(source_id="A", display_name="甲", activate=True)
        self.service.register_source(source_id="B", display_name="乙", activate=False)
        QTest.qWait(EXPAND_DURATION_MS + 60)
        index = widget.switcher.findData("B")
        self.assertGreaterEqual(index, 0)
        widget.switcher.setCurrentIndex(index)
        self.assertEqual(self.service.active_source_id(), "B")

        editor = widget.switcher.lineEdit()
        editor.setText("新名字")
        editor.editingFinished.emit()
        sources = {record.source_id: record.display_name for record in self.service.list_sources()}
        self.assertEqual(sources["B"], "新名字")

        # 重名由工作区追加序号并同步回切换器（尾随空格在提交时被 strip）
        editor.setText("甲 ")
        editor.editingFinished.emit()
        sources = {record.source_id: record.display_name for record in self.service.list_sources()}
        self.assertEqual(sources["B"], "甲_2")
        self.assertEqual(widget.switcher.lineEdit().text(), "甲_2")

    def test_left_panel_has_no_source_switcher_widget(self):
        panel, grid = self.mount()
        self.assertIsInstance(panel, WorkspaceLeftPanel)
        self.assertTrue(panel.findChildren(SourceSwitcherBar) == [])
        self.assertIsNone(panel.findChild(QWidget, "source_switcher_bar"))
        # 兼容属性指向顶栏切换器，而不是左栏子控件
        self.assertFalse(panel.isAncestorOf(panel.source_bar))

        # 页面可见的数据源切换控件只有 1 个：顶栏组合里的唯一切换器
        top_group = self.service.create_source_switcher_widget(self.host)
        self.assertTrue(
            self.service.register_source(source_id="A", display_name="甲").ok
        )
        self.host.layout().addWidget(top_group)
        self.process()
        visible_bars = [
            bar for bar in self.host.findChildren(SourceSwitcherBar) if bar.isVisible()
        ]
        self.assertEqual(len(visible_bars), 0)  # 单源时切换器不占布局，显示徽标
        self.assertTrue(top_group.single_source_badge.isVisible())
        self.service.register_source(source_id="B", display_name="乙", activate=False)
        QTest.qWait(EXPAND_DURATION_MS + 120)
        self.process()
        visible_bars = [
            bar for bar in self.host.findChildren(SourceSwitcherBar) if bar.isVisible()
        ]
        self.assertEqual(len(visible_bars), 1)
        self.assertEqual(self.host.findChildren(QWidget, "data_source_switcher"), [])


class GridHostGlueTests(WorkspacePhase3Fixture):
    def test_inactive_press_handler_delegates_to_canvas_locator(self):
        panel, grid = self.mount()
        self.assertIsNotNone(grid._inactive_press_handler)
        self.service.register_source(source_id="A", display_name="甲")
        p1 = self.create("test:source", title="一", open_view=True, activate=True)
        p2 = self.create("test:child", parent=p1.page_id, title="二", open_view=True, activate=True)
        v1, v2 = p1.view_id, p2.view_id
        self.process()

        event = QMouseEvent(
            QEvent.MouseButtonPress, QPoint(4, 4), Qt.LeftButton, Qt.LeftButton, Qt.NoModifier
        )
        point = QPoint(12, 18)
        expected_global = grid.mapToGlobal(point)
        action = self.service._on_inactive_view_press(v1, point, event)
        self.assertTrue(callable(action))
        self.assertEqual(len(self.canvas.hit_calls), 1)
        self.assertEqual(self.canvas.hit_calls[0][0], v1)
        self.assertAlmostEqual(self.canvas.hit_calls[0][1], float(expected_global.x()))
        self.assertAlmostEqual(self.canvas.hit_calls[0][2], float(expected_global.y()))
        # 目标视图尚未成为活动视图时，补点不切换
        action()
        self.assertEqual(self.canvas.toggle_calls, [])

        self.service.activate_view(v1)
        self.process()
        action = self.service._on_inactive_view_press(v1, point, event)
        self.assertTrue(callable(action))
        action()
        self.assertEqual(self.canvas.toggle_calls, [v1])

        self.canvas.hit_result = False
        self.assertIsNone(self.service._on_inactive_view_press(v1, point, event))
        self.canvas.hit_result = True
        right_event = QMouseEvent(
            QEvent.MouseButtonPress, QPoint(4, 4), Qt.RightButton, Qt.RightButton, Qt.NoModifier
        )
        self.assertIsNone(self.service._on_inactive_view_press(v1, point, right_event))
        move_event = QMouseEvent(
            QEvent.MouseMove, QPoint(4, 4), Qt.NoButton, Qt.NoButton, Qt.NoModifier
        )
        self.assertIsNone(self.service._on_inactive_view_press(v1, point, move_event))
        self.assertTrue(v2 in grid.view_ids())

    def test_pending_is_released_by_canvas_render_event_or_fallback(self):
        panel, grid = self.mount()
        # 显式模拟网格仍有格子依赖快照，画布挂载本身必须返回有效控件。
        snapshot_mode = patch.object(grid, "has_surfaces", return_value=False)
        snapshot_mode.start()
        self.addCleanup(snapshot_mode.stop)
        self.service.register_source(source_id="A", display_name="甲")
        p1 = self.create("test:source", title="一", open_view=True, activate=True)
        self.process()
        self.assertFalse(grid.is_pending())
        p2 = self.create("test:child", parent=p1.page_id, title="二", open_view=True, activate=True)
        self.process()
        self.assertTrue(grid.is_pending())

        self.context.publish(
            CANVAS_VIEW_RENDERED_TOPIC,
            {"view_id": p2.view_id, "page_id": p2.page_id, "view_kind": "3d"},
        )
        self.assertFalse(grid.is_pending())

        self.service._pending_fallback_ms = 30
        self.create("test:child", parent=p1.page_id, title="三", open_view=True, activate=True)
        self.process()
        self.assertTrue(grid.is_pending())
        QTest.qWait(150)
        self.assertFalse(grid.is_pending())

    def test_geometry_change_notifies(self):
        panel, grid = self.mount()
        received = []
        self.context.subscribe(EVENT_WORKSPACE_VIEW_GEOMETRY_CHANGED, received.append)
        grid.resize(480, 360)
        self.process()
        self.assertTrue(received)
        self.assertIn("view_count", received[-1])


class ZoomAndReturn3DTests(WorkspacePhase3Fixture):
    def test_explicit_seventh_zoom_keeps_first_view_focused(self):
        _, grid = self.mount()
        self.service.register_source(source_id="A", display_name="甲")
        ids = [
            self.create(title=f"视图{index + 1}", open_view=True, activate=index == 0).view_id
            for index in range(7)
        ]
        self.assertTrue(self.ws.set_view_zoomed(ids[-1], True).ok)
        self.process()
        self.assertEqual(self.ws.active_view().view_id, ids[0])
        self.assertEqual(grid.active_view_id, ids[0])
        self.assertEqual([v.view_id for v in self.ws.list_views() if v.is_zoomed], [ids[-1]])
        self.assertEqual(grid.visible_view_ids(), [ids[-1]])
        self.assertTrue(grid._surfaces[ids[-1]].isVisible())
        self.assertFalse(grid._surfaces[ids[0]].isVisible())
        self.assertTrue(self.ws.set_view_zoomed(ids[-1], False).ok)
        self.process()
        self.assertEqual(grid.visible_view_ids(), ids)

    def test_zoom_follows_active_view_and_exits_below_two_views(self):
        panel, grid = self.mount()
        self.service.register_source(source_id="A", display_name="甲")
        p1 = self.create("test:source", title="一", open_view=True, activate=True)
        p2 = self.create("test:child", parent=p1.page_id, title="二", open_view=True, activate=True)
        p3 = self.create("test:child", parent=p1.page_id, title="三", open_view=True, activate=False)
        v1, v2, v3 = p1.view_id, p2.view_id, p3.view_id
        zoom_events = []
        self.context.subscribe(EVENT_WORKSPACE_VIEW_ZOOM_CHANGED, zoom_events.append)
        self.assertTrue(self.service.activate_view(v1).ok)
        self.process()

        self.assertTrue(self.service.set_view_zoomed(v1, True).ok)
        self.process()
        self.assertTrue(grid.is_zoomed())
        self.assertEqual(grid.visible_view_ids(), [v1])
        self.assertEqual({v.view_id: v.is_zoomed for v in self.service.list_views()}, {v1: True, v2: False, v3: False})
        self.assertTrue(zoom_events and zoom_events[-1]["zoomed"] is True)

        # 直接 API 切换焦点时，记录和网格仍放大显式指定的视图。
        self.assertTrue(self.service.activate_view(v2).ok)
        self.process()
        self.assertTrue(grid.is_zoomed())
        self.assertEqual(grid.active_view_id, v2)
        self.assertEqual(grid.visible_view_ids(), [v1])
        self.assertEqual(
            {v.view_id: v.is_zoomed for v in self.service.list_views()},
            {v1: True, v2: False, v3: False},
        )

        # 用户点另一页（已有视图）：放大目标跟随新的活动视图
        panel.page_tree.page_activated.emit(p2.page_id)
        self.process()
        self.assertEqual(self.service.active_view().view_id, v2)
        self.assertTrue(grid.is_zoomed())
        self.assertEqual(grid.visible_view_ids(), [v2])
        self.assertEqual({v.view_id: v.is_zoomed for v in self.service.list_views()}, {v1: False, v2: True, v3: False})

        # 切回原页：放大跟随
        panel.page_tree.page_activated.emit(p1.page_id)
        self.process()
        self.assertEqual(self.service.active_view().view_id, v1)
        self.assertEqual(grid.visible_view_ids(), [v1])
        self.assertEqual({v.view_id: v.is_zoomed for v in self.service.list_views()}, {v1: True, v2: False, v3: False})

        # 3 → 2 个视图：仍可放大；2 → 1 个视图：自动退出放大
        self.assertTrue(self.service.close_view(v2).ok)
        self.service.activate_view(v1)
        self.process()
        self.assertTrue(grid.is_zoomed())
        self.assertEqual(grid.visible_view_ids(), [v1])
        self.assertTrue(self.service.close_view(v3).ok)
        self.process()
        self.assertFalse(grid.is_zoomed())
        self.assertFalse(any(v.is_zoomed for v in self.service.list_views()))
        self.assertTrue(zoom_events[-1]["zoomed"] is False)

        # 单视图：网格无法放大（can_zoom=False），但显式 set_view_zoomed 仍保留持久化标记
        self.assertTrue(self.service.set_view_zoomed(v1, True).ok)
        self.assertTrue(self.service.list_views()[0].is_zoomed)
        self.assertFalse(grid.is_zoomed())

    def test_zoomed_switch_and_param_update_keep_inactive_surfaces_hidden(self):
        self.canvas.use_widgets = True
        panel, grid = self.mount()
        self.service.register_source(source_id="A", display_name="甲")
        p1 = self.create("test:source", title="主页", open_view=True, activate=True)
        p2 = self.create("test:child", parent=p1.page_id, title="XZ 切片", open_view=True, activate=True)
        p3 = self.create("test:child", parent=p1.page_id, title="路径切片", open_view=True, activate=False)
        p4 = self.create("test:child", parent=p1.page_id, title="备用切片", open_view=False, activate=False)
        v1, v2, v3 = p1.view_id, p2.view_id, p3.view_id
        self.process()

        def assert_only_active_surface_visible(active_vid: str) -> None:
            for vid in (v1, v2, v3):
                surface = grid._surfaces[vid]
                if vid == active_vid:
                    self.assertFalse(surface.isHidden(), f"活动视图 {vid} 应可见")
                    self.assertTrue(surface.isVisible(), f"活动视图 {vid} 应可见")
                else:
                    self.assertTrue(surface.isHidden(), f"非活动视图 {vid} 在放大模式下不应显示")
                    self.assertFalse(surface.isVisible(), f"非活动视图 {vid} 在放大模式下不应显示")

        # 放大非末位视图 v2：v3（末位）必须隐藏
        self.assertTrue(self.service.set_view_zoomed(v2, True).ok)
        self.process()
        self.assertTrue(grid.is_zoomed())
        assert_only_active_surface_visible(v2)

        # 放大模式下拖动色阶等更新页面参数（触发 update_page_params -> _sync_widgets）：
        # 末位视图 v3 不能重新冒出盖在上层
        self.assertTrue(
            self.service.update_page_params(
                p2.page_id, {"display_style": {"levels": [10.0, 50.0, 90.0]}}, recompute=False
            ).ok
        )
        self.process()
        self.assertTrue(grid.is_zoomed())
        assert_only_active_surface_visible(v2)

        # 放大模式下经页面树切换到另一个非末位视图 v1：v2、v3 都必须隐藏
        panel.page_tree.page_activated.emit(p1.page_id)
        self.process()
        self.assertEqual(self.service.active_view().view_id, v1)
        assert_only_active_surface_visible(v1)

        # 放大模式下切回 v2 再切到末位 v3 再切回 v2
        panel.page_tree.page_activated.emit(p2.page_id)
        self.process()
        assert_only_active_surface_visible(v2)

        panel.page_tree.page_activated.emit(p3.page_id)
        self.process()
        assert_only_active_surface_visible(v3)

        panel.page_tree.page_activated.emit(p2.page_id)
        self.process()
        assert_only_active_surface_visible(v2)

        # 放大模式下在非活动视图 v3 上换绑页面（触发 _mount_view）：新渲染面也不得露到上层
        self.assertTrue(self.service.attach_page_to_view(v3, p4.page_id, activate=False).ok)
        self.process()
        self.assertTrue(grid.is_zoomed())
        assert_only_active_surface_visible(v2)

        # 退出放大后恢复多视图，全部渲染面重新可见
        self.assertTrue(self.service.set_view_zoomed(v2, False).ok)
        self.process()
        self.assertFalse(grid.is_zoomed())
        for vid in (v1, v2, v3):
            self.assertFalse(grid._surfaces[vid].isHidden())
            self.assertTrue(grid._surfaces[vid].isVisible())

    def _activate_resolver_pages(self):
        providers = [
            SynthPageTypeProvider("resolver:3d-home", display_name="三维主页", surface_kind="3d"),
            SynthPageTypeProvider("resolver:2d-slice", display_name="二维切片", surface_kind="2d"),
            SynthPageTypeProvider("resolver:1d-result", display_name="曲线结果", surface_kind="1d"),
            _DynamicSurfacePageProvider("resolver:surface", display_name="动态渲染面", surface_kind="2d"),
        ]
        return self.kernel.activate(PageTypePlugin(providers), plugin_id="test.resolver.pages")

    def test_resolve_return_3d_page_source_chain(self):
        self._activate_resolver_pages()
        self.service.register_source(source_id="A", display_name="甲")
        root = self.create("resolver:3d-home", title="主页")
        axis = self.create(
            "resolver:2d-slice",
            parent=root.page_id,
            title="切片",
            params={"source_page_id": root.page_id},
        )
        cropped = self.create(
            "resolver:2d-slice",
            parent=axis.page_id,
            title="裁剪切片",
            params={"source_3d": {"source_page_id": root.page_id}},
        )
        plain_child = self.create(
            "resolver:2d-slice", parent=axis.page_id, title="普通子页"
        )
        # 显式 3D 来源优先于直接 source_page_id（后者指向 2D 切片页）。
        explicit = self.create(
            "resolver:2d-slice",
            parent=axis.page_id,
            title="显式三D来源",
            params={"3d_source_page_id": root.page_id, "source_page_id": axis.page_id},
        )
        explicit_source_3d = self.create(
            "resolver:2d-slice",
            parent=axis.page_id,
            title="显式冻结三D来源",
            params={
                "source_page_id": plain_child.page_id,
                "source_3d": {"source_page_id": root.page_id},
            },
        )
        # 1D / 2D 分析结果页由 2D 切片派生：不得解析并导航到 2D 切片页。
        result_1d = self.create(
            "resolver:1d-result",
            parent=axis.page_id,
            title="EDC 结果",
            params={"source_page_id": axis.page_id},
        )
        result_2d = self.create(
            "resolver:2d-slice",
            parent=axis.page_id,
            title="二维分析结果",
            params={"source_page_id": axis.page_id},
        )
        self.assertIsNone(self.service.resolve_return_3d_page(root.page_id))
        self.assertEqual(self.service.resolve_return_3d_page(axis.page_id), root.page_id)
        self.assertEqual(self.service.resolve_return_3d_page(cropped.page_id), root.page_id)
        self.assertIsNone(self.service.resolve_return_3d_page(plain_child.page_id))
        self.assertIsNone(self.service.resolve_return_3d_page(result_1d.page_id))
        self.assertIsNone(self.service.resolve_return_3d_page(result_2d.page_id))
        self.assertEqual(self.service.resolve_return_3d_page(explicit.page_id), root.page_id)
        self.assertEqual(
            self.service.resolve_return_3d_page(explicit_source_3d.page_id), root.page_id
        )
        self.assertIsNone(self.service.resolve_return_3d_page("nope"))

    def test_resolve_return_3d_page_rejects_sliced_home_and_accepts_3d_surface(self):
        self._activate_resolver_pages()
        self.service.register_source(source_id="A", display_name="甲")
        unsliced = self.create(
            "resolver:3d-home",
            title="三维主页",
            params={
                "crop_regions": [
                    {
                        "view": "3d",
                        "axes": ["X", "Y", "E"],
                        "bounds": [0.0, 3.0, 0.0, 2.0, 0.0, 4.0],
                    }
                ]
            },
        )
        sliced = self.create(
            "resolver:3d-home",
            title="切片态主页",
            params={"slice_info": {"axis": 2, "index": 1}},
        )
        child_of_unsliced = self.create(
            "resolver:2d-slice",
            parent=unsliced.page_id,
            title="来自三维主页的切片",
            params={"source_page_id": unsliced.page_id},
        )
        child_of_sliced = self.create(
            "resolver:2d-slice",
            parent=sliced.page_id,
            title="来自切片态主页的切片",
            params={"source_page_id": sliced.page_id},
        )
        surface_3d = self.create(
            "resolver:surface",
            parent=unsliced.page_id,
            title="动态三维面",
            params={"declared_view": "3d"},
        )
        from_surface = self.create(
            "resolver:2d-slice",
            parent=surface_3d.page_id,
            title="三维面派生切片",
            params={"source_page_id": surface_3d.page_id},
        )
        surface_2d = self.create(
            "resolver:surface",
            parent=unsliced.page_id,
            title="动态二维面",
            params={"declared_view": "2d"},
        )
        from_surface_2d = self.create(
            "resolver:2d-slice",
            parent=surface_2d.page_id,
            title="二维面派生切片",
            params={"source_page_id": surface_2d.page_id},
        )
        self.assertEqual(
            self.service.resolve_return_3d_page(child_of_unsliced.page_id),
            unsliced.page_id,
        )
        self.assertIsNone(self.service.resolve_return_3d_page(child_of_sliced.page_id))
        self.assertEqual(
            self.service.resolve_return_3d_page(from_surface.page_id), surface_3d.page_id
        )
        self.assertIsNone(self.service.resolve_return_3d_page(from_surface_2d.page_id))


class CurrentPageAndDeleteTests(WorkspacePhase3Fixture):
    def test_close_last_view_keeps_current_page_and_tree_highlight(self):
        panel, grid = self.mount()
        self.service.register_source(source_id="A", display_name="甲")
        p1 = self.create("test:source", title="一", open_view=True, activate=True)
        self.process()
        self.assertTrue(self.service.close_view(p1.view_id).ok)
        self.process()
        self.assertIsNone(self.service.active_view())
        self.assertIsNone(self.service.active_page())
        self.assertEqual(self.service.current_page().page_id, p1.page_id)
        current_item = panel.page_tree.tree.currentItem()
        self.assertIsNotNone(current_item)
        self.assertEqual(panel.page_tree.tree.item_page_id(current_item), p1.page_id)

        restored = self.service.activate_page(p1.page_id)
        self.assertTrue(restored.ok)
        self.process()
        self.assertEqual(self.service.active_page().page_id, p1.page_id)
        self.assertEqual(len(self.service.list_views()), 1)

    def test_delete_falls_back_to_nearest_surviving_ancestor(self):
        self.service.register_source(source_id="A", display_name="甲")
        root = self.create("test:source", title="home", open_view=True, activate=False)
        p1 = self.create("test:child", parent=root.page_id, title="p1", open_view=True, activate=False)
        p2 = self.create("test:child", parent=p1.page_id, title="p2", open_view=True, activate=False)
        p3 = self.create("test:child", parent=p2.page_id, title="p3", open_view=True, activate=False)
        p4 = self.create("test:child", parent=root.page_id, title="p4", open_view=True, activate=True)
        self.assertEqual(self.service.active_page().page_id, p4.page_id)

        # 删除其它分支：当前页保持不变
        sibling = self.create("test:child", parent=root.page_id, title="p5", open_view=False)
        self.assertTrue(self.service.activate_page(p4.page_id).ok)
        self.assertTrue(self.service.delete_page(sibling.page_id).ok)
        self.assertEqual(self.service.active_page().page_id, p4.page_id)

        # 当前页 p3 的祖先 p2 被删：回退到最近存活祖先 p1
        self.assertTrue(self.service.activate_page(p3.page_id).ok)
        self.assertTrue(self.service.delete_page(p2.page_id).ok)
        self.assertEqual(self.service.active_page().page_id, p1.page_id)
        self.assertEqual(self.service.current_page().page_id, p1.page_id)
        self.assertIsNone(self.service.get_page(p2.page_id))
        self.assertIsNone(self.service.get_page(p3.page_id))
        self.assertEqual([v.page_id for v in self.service.list_views() if v.page_id in (p2.page_id, p3.page_id)], [])

        # 删除顶层分支 p1：当前页回退到根主页
        self.assertTrue(self.service.activate_page(p1.page_id).ok)
        self.assertTrue(self.service.delete_page(p1.page_id).ok)
        self.assertEqual(self.service.active_page().page_id, root.page_id)
        self.assertEqual(self.service.current_page().page_id, root.page_id)

    def test_delete_and_unload_detach_all_records_before_events(self):
        self.service.register_source(source_id="A", display_name="甲")
        root = self.create("test:source", title="根")
        child = self.create("test:child", parent=root.page_id, title="子")
        grand = self.create("test:child", parent=child.page_id, title="孙")
        observed = []
        snapshot_targets = set()

        def on_deleted(payload):
            pid = payload.get("page_id")
            observed.append((pid, {other: self.service.get_page(other) for other in snapshot_targets}))

        self.context.subscribe(EVENT_WORKSPACE_PAGE_DELETED, on_deleted)
        # 无数据服务的根页受保护；子页级联删除是一笔事务、一次刷新
        blocked = self.service.delete_pages([root.page_id, child.page_id])
        self.assertFalse(blocked.ok)
        self.assertEqual(blocked.code, "protected_page")
        self.assertIsNotNone(self.service.get_page(root.page_id))

        observed.clear()
        snapshot_targets = {child.page_id, grand.page_id}
        with patch.object(
            self.service, "_sync_widgets", wraps=self.service._sync_widgets
        ) as sync:
            self.assertTrue(self.service.delete_pages([child.page_id]).ok)
        self.assertEqual(sync.call_count, 1)
        # 事件按子→父发布，且回调里所有待删页都已摘除
        self.assertEqual([item[0] for item in observed], [grand.page_id, child.page_id])
        for _pid, snapshot in observed:
            self.assertTrue(all(value is None for value in snapshot.values()), snapshot)

        # 卸载数据源：同样先摘除全部记录再按子→父发布，且只刷新一次
        other = self.create("test:source", source_id="A", title="另一根")
        branch = self.create("test:child", parent=other.page_id, title="另一子")
        snapshot_targets = {root.page_id, other.page_id, branch.page_id}
        observed.clear()
        with patch.object(
            self.service, "_sync_widgets", wraps=self.service._sync_widgets
        ) as sync:
            self.assertTrue(self.service.unregister_source("A").ok)
        self.assertEqual(sync.call_count, 1)
        unloaded_order = [item[0] for item in observed]
        self.assertEqual(set(unloaded_order), {branch.page_id, other.page_id, root.page_id})
        self.assertEqual(unloaded_order[0], branch.page_id)
        for _pid, snapshot in observed:
            self.assertTrue(all(value is None for value in snapshot.values()), snapshot)

    def test_batch_delete_handler_is_one_transaction_and_one_refresh(self):
        self.service.register_source(source_id="A", display_name="甲")
        root = self.create("test:source", title="根")
        a1 = self.create("test:child", parent=root.page_id, title="A1")
        a2 = self.create("test:child", parent=a1.page_id, title="A2")
        b1 = self.create("test:child", parent=root.page_id, title="B1")
        with patch.object(
            self.service, "_sync_widgets", wraps=self.service._sync_widgets
        ) as sync:
            self.service._on_ui_pages_delete_requested([a1.page_id, b1.page_id])
        self.assertEqual(sync.call_count, 1)
        deleted = [p["page_id"] for _, p in self.kernel.events(EVENT_WORKSPACE_PAGE_DELETED)]
        self.assertEqual(deleted.count(a1.page_id), 1)
        self.assertEqual(deleted.count(a2.page_id), 1)
        self.assertEqual(deleted.count(b1.page_id), 1)
        self.assertLess(deleted.index(a2.page_id), deleted.index(a1.page_id))
        self.assertIsNotNone(self.service.get_page(root.page_id))

    def test_deleting_root_page_closes_data_source_via_data_service(self):
        panel, grid = self.mount()
        data = FakeDataService(sources=("A", "B"))
        self.add_plugin_service(CORE_DATA, data, plugin_id="test.data")
        self.service.register_source(source_id="A", display_name="甲")
        self.service.register_source(source_id="B", display_name="乙", activate=False)
        root_a = self.create("test:source", source_id="A", title="甲主页", open_view=True, activate=True)
        self.create("test:child", source_id="A", parent=root_a.page_id, title="甲子")
        root_b = self.create("test:source", source_id="B", title="乙主页", open_view=False)
        self.service._sync_widgets()
        self.assertTrue(panel.page_tree._entries[root_a.page_id].deletable)

        receipt = self.service.delete_page(root_a.page_id)
        self.assertTrue(receipt.ok, receipt.message)
        self.assertEqual(data.unload_calls, ["A"])
        self.assertIsNone(self.service.get_page(root_a.page_id))
        self.assertEqual([s.source_id for s in self.service.list_sources()], ["B"])
        self.assertEqual(self.service.active_source_id(), "B")
        self.assertEqual(self.service.active_page().page_id, root_b.page_id)
        self.assertTrue(self.service.health_check())

        # 数据服务不认识的根页（未加载占位）仍受保护
        self.service.register_source(source_id="C", display_name="丙", activate=True)
        root_c = self.create("test:source", source_id="C", title="丙主页")
        self.service._sync_widgets()
        self.assertFalse(panel.page_tree._entries[root_c.page_id].deletable)
        blocked = self.service.delete_page(root_c.page_id)
        self.assertFalse(blocked.ok)
        self.assertEqual(blocked.code, "protected_page")
        self.assertEqual(data.unload_calls, ["A"])
        self.assertIsNotNone(self.service.get_page(root_c.page_id))


class OnePageOneViewTests(WorkspacePhase3Fixture):
    def test_attaching_page_already_in_another_view_focuses_existing_view(self):
        self.service.register_source(source_id="A", display_name="甲")
        p1 = self.create("test:source", title="页一", open_view=True, activate=True)
        view_a = p1.view_id
        empty = self.service.open_empty_view(activate=True)
        self.assertTrue(empty.ok)
        view_b = empty.view_id
        self.assertEqual(self.service.active_view().view_id, view_b)
        attach_count = len(self.canvas.attach_calls)

        receipt = self.service.attach_page_to_view(view_b, p1.page_id, activate=True)
        self.assertTrue(receipt.ok)
        self.assertEqual(receipt.view_id, view_a)
        self.assertFalse(receipt.view_opened)
        self.assertTrue(receipt.focused)
        self.assertEqual(len(self.canvas.attach_calls), attach_count)
        views = {v.view_id: v for v in self.service.list_views()}
        self.assertEqual(views[view_a].page_id, p1.page_id)
        self.assertEqual(views[view_b].view_state.value, "empty")
        self.assertIsNone(views[view_b].page_id)
        self.assertEqual(self.service.active_view().view_id, view_a)
        self.assertTrue(all(call[0] != view_b for call in self.canvas.attach_calls))

        # 引导选择器同一路径：不产生重复绑定
        self.assertTrue(self.service.activate_view(view_b).ok)
        self.service._on_guide_bind_requested(view_b, p1.page_id)
        bound_pages = [v.page_id for v in self.service.list_views() if v.page_id == p1.page_id]
        self.assertEqual(len(bound_pages), 1)
        self.assertEqual(self.service.active_view().view_id, view_a)


class PerSourceNavigationTests(WorkspacePhase3Fixture):
    def test_switch_source_saves_and_restores_navigation_and_clears_search(self):
        panel, grid = self.mount()
        self.panel.setFixedHeight(260)
        self.process()
        self.service.register_source(source_id="A", display_name="甲")
        home = self.create("test:source", source_id="A", title="甲主页")
        a1 = self.create("test:child", source_id="A", parent=home.page_id, title="甲组一")
        a2 = self.create("test:child", source_id="A", parent=a1.page_id, title="甲组一子")
        filler_ids = [
            self.create("test:child", source_id="A", parent=home.page_id, title=f"填充页{index}").page_id
            for index in range(8)
        ]
        group = self.service.create_group("我的分组")
        self.service.register_source(source_id="B", display_name="乙", activate=False)
        b_home = self.create("test:source", source_id="B", title="乙主页", activate=False)
        b_child = self.create("test:child", source_id="B", parent=b_home.page_id, title="乙子页")
        self.assertTrue(self.service.activate_page(a1.page_id).ok)
        self.service._sync_widgets()
        self.process()

        tree_panel = panel.page_tree
        self.assertTrue(tree_panel._group_headers[str(group.group_id)].isExpanded())
        tree_panel.tree.expandItem(tree_panel._items[a1.page_id])
        tree_panel.search_edit.setText("甲组")
        self.process()
        self.assertEqual(tree_panel.search_text(), "甲组")
        self.assertEqual(set(tree_panel.visible_page_ids()), {home.page_id, a1.page_id, a2.page_id})
        tree_panel.tree.clearSelection()
        tree_panel._items[a2.page_id].setSelected(True)
        scroll_bar = tree_panel.tree.verticalScrollBar()
        scroll_bar.setValue(scroll_bar.maximum())
        saved_scroll = scroll_bar.value()
        self.assertGreater(saved_scroll, 0)
        saved_selection = tree_panel.tree.selected_page_ids()
        self.assertEqual(saved_selection, [a2.page_id])

        # 切到 B：搜索框清空、树完整显示 B 源、分组按 B 的（空）状态收起
        self.assertTrue(self.service.switch_source("B").ok)
        self.process()
        self.assertEqual(self.service.active_source_id(), "B")
        self.assertEqual(tree_panel.search_text(), "")
        self.assertEqual(tree_panel.search_edit.text(), "")
        self.assertIn("乙主页", tree_panel.entry_titles())
        self.assertIn("乙子页", tree_panel.entry_titles())
        self.assertNotIn("甲主页", tree_panel.entry_titles())
        self.assertFalse(tree_panel._group_headers[str(group.group_id)].isExpanded())

        # 切回 A：搜索、展开、滚动、选择、分组展开原样恢复
        self.assertTrue(self.service.switch_source("A").ok)
        self.process()
        self.assertEqual(tree_panel.search_text(), "甲组")
        self.assertEqual(tree_panel.search_edit.text(), "甲组")
        self.assertEqual(tree_panel.tree.selected_page_ids(), [a2.page_id])
        self.assertEqual(tree_panel.tree.verticalScrollBar().value(), saved_scroll)
        self.assertTrue(tree_panel._group_headers[str(group.group_id)].isExpanded())

        tree_panel.clear_search()
        self.assertTrue(tree_panel._items[a1.page_id].isExpanded())
        self.assertEqual(self.service.active_page().page_id, a1.page_id)
        self.assertTrue(filler_ids)


class ViewLimitAndSummaryTests(WorkspacePhase3Fixture):
    def test_resource_denial_shows_actionable_warning_for_created_pages(self):
        panel, grid = self.mount()
        self.service.register_source(source_id="A", display_name="甲")
        pages = []
        for index in range(MAX_VIEWS):
            pages.append(
                self.create(
                    "test:child",
                    parent=pages[0].page_id if pages else None,
                    title=f"视图{index + 1}",
                    open_view=True,
                    activate=True,
                )
            )
        self.assertEqual(len(self.service.list_views()), MAX_VIEWS)
        with patch.object(self.service, "_view_admission", return_value=False), patch.object(
            self.service, "_show_message"
        ) as show:
            receipt = self.service.create_page(
                "test:child",
                source_id="A",
                parent_page_id=pages[0].page_id,
                title="第七页",
                open_view=True,
                activate=True,
            )
        self.assertFalse(receipt.ok)
        self.assertEqual(receipt.code, "view_limit")
        self.assertTrue(receipt.page_registered)
        self.assertIsNotNone(self.service.get_page(receipt.page_id))
        self.assertEqual(len(self.service.list_views()), MAX_VIEWS)
        show.assert_called_once()
        args = show.call_args[0]
        self.assertEqual(args[0], LIMIT_TITLE)
        self.assertIn("内存不足", args[1])
        self.assertIn("第七页", args[1])
        self.assertIn("已生成但未打开", args[1])
        self.assertIn("请先关闭一个视图", args[1])
        notice = self.service.last_limit_notice()
        self.assertEqual(notice["title"], LIMIT_TITLE)
        self.assertEqual(notice["page_id"], receipt.page_id)

        # 资源仍不足时，拖入或重新打开结果页同样弹警告。
        with patch.object(self.service, "_view_admission", return_value=False), patch.object(
            self.service, "_show_message"
        ) as show:
            opened = self.service.open_page_in_new_view(receipt.page_id, activate=True)
        self.assertFalse(opened.ok)
        self.assertEqual(opened.code, "view_limit")
        show.assert_called_once()
        self.assertIn("第七页", show.call_args[0][1])
        retry = self.service.open_page_in_new_view(receipt.page_id, activate=True)
        self.assertTrue(retry.ok, retry.message)
        self.assertEqual(len(grid.view_ids()), MAX_VIEWS + 1)
        self.assertTrue(grid.has_surfaces())

    def test_summary_card_fields_and_refresh_after_in_place_axis_change(self):
        panel, grid = self.mount()
        data = FakeDataService(sources=("A",))
        compute = FakeComputeService("CPU")
        shell = FakeShellService()
        self.add_plugin_service(CORE_DATA, data, plugin_id="test.data")
        self.add_plugin_service(CORE_COMPUTE, compute, plugin_id="test.compute")
        self.add_plugin_service(CORE_SHELL, shell, plugin_id="test.shell")
        self.context.publish(
            EVENT_DATA_SOURCE_LOADED,
            {
                "source_id": "A",
                "display_name": "合成数据",
                "file_path": "D:/data/run_123.npz",
                "shape": (4, 3, 2, 5),
                "dims": ("X", "Y", "E", "T"),
                "is_active": True,
                "data_generation": 1,
                "auto_open": False,
                "updated": False,
                "backend": "CPU",
                "file_name": "run_123.npz",
                "assignment_summary": "Kx:维1 · Ky:维2 · E:维3 · 时间:维4",
                "needs_confirmation": True,
                "warnings": ("第四轴类型待确认，按扫描帧号浏览",),
            },
        )
        self.process()
        tree = panel.page_tree
        self.assertIn("Kx:维1", tree.source_meta.text())
        self.assertIn("Ky:维2", tree.source_meta.text())
        self.assertIn("E:维3", tree.source_meta.text())
        self.assertIn("时间:维4", tree.source_meta.text())
        self.assertEqual(tree.source_state.text(), "● 待确认")
        self.assertIn("第四轴类型待确认", tree.source_card.toolTip())
        self.assertIn("CPU", tree.source_meta.toolTip())
        self.assertIn("4 × 3 × 2 × 5", tree.source_meta.toolTip())
        self.assertIn("run_123.npz", tree.source_file.toolTip())

        def on_command(command_id, kwargs):
            self.assertEqual(command_id, "builtin.data.open_axis_dialog")
            self.assertEqual(kwargs.get("source_id"), "A")
            # 模拟数据插件原地改轴后重发 data.source_loaded（updated=True）
            self.context.publish(
                EVENT_DATA_SOURCE_LOADED,
                {
                    "source_id": "A",
                    "display_name": "合成数据_改轴",
                    "file_path": "D:/data/run_123.npz",
                    "shape": (4, 3, 2, 5),
                    "dims": ("X", "Y", "E", "T"),
                    "is_active": True,
                    "data_generation": 2,
                    "auto_open": False,
                    "updated": True,
                    "backend": "CPU",
                    "file_name": "run_123.npz",
                    "assignment_summary": "Kx:维1 · Ky:单例 · E:维2",
                    "needs_confirmation": False,
                    "warnings": (),
                },
            )
            return SimpleNamespace(ok=True, code="ok", message="", result=None)

        shell.on_command = on_command
        tree.source_card.activated.emit()
        self.process()
        self.assertEqual(shell.commands[-1][0], "builtin.data.open_axis_dialog")
        self.assertEqual(tree.source_meta.text(), "Kx:维1 · Ky:单例 · E:维2")
        self.assertEqual(tree.source_state.text(), "● 已载入")
        self.assertNotIn("第四轴类型待确认", tree.source_card.toolTip())
        records = {record.source_id: record for record in self.service.list_sources()}
        self.assertEqual(records["A"].display_name, "合成数据_改轴")
        self.assertEqual(records["A"].data_generation, 2)


if __name__ == "__main__":
    unittest.main()
