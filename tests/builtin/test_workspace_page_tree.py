# -*- coding: utf-8 -*-
"""builtin.workspace 常驻页面树：层级、点击/键盘、展开记忆、搜索、同级排序、树内改名、分组。

迁移自 tests/ui/test_page_tree.py：夹具从 1.x ResultWorkspace 改为 2.0
WorkspaceService + WorkspaceLeftPanel，断言逐条保留（图标断言改为验证页型提供者
经 ext.page_types 声明的 icon_name 贡献）。2.0 不再有独立的 ResultWorkspace
导航栏宽度 QSplitter（改由外壳区域承载），因此原 NavWidthTests 与跨会话标签顺序持久化
用例不在本模块重复，相关偏差见交接报告的等价结论表。
"""
import os
import unittest
import uuid
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtCore import QEvent, QMimeData, QObject, QPoint, QSize, Qt, pyqtSignal
from PyQt5.QtGui import QDropEvent, QKeyEvent, QMouseEvent
from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import QAbstractItemView, QApplication, QMenu, QTreeWidget, QVBoxLayout, QWidget

from bandscope.builtin.workspace.page_tree import (
    PageTreeEntry,
    PageTreePanel,
    page_icon_name,
)
from bandscope.builtin.workspace.view_mime import PAGE_MIME
from bandscope.contracts.services import EVENT_WORKSPACE_PAGE_DELETED, EXT_SHELL_REGIONS
from bandscope.ui import theme
from tests.builtin.test_workspace_support import SynthPageTypeProvider, make_workspace

HOME_ID = "home"

NESTED = [
    ("p1", "A 组", None, "axis_integral"),
    ("p2", "B 组", "p1", "slice_dos"),
    ("p3", "C 组", "p2", "axis_integral"),
    ("p4", "D 组", None, "axis_integral"),
]


def page_spec(page_id, title, kind="axis_integral", **kwargs):
    """测试建页描述：2.0 create_page 参数由夹具翻译。"""
    params = dict(kwargs.pop("params", {}) or {})
    source_page_id = kwargs.pop("source_page_id", None)
    return SimpleNamespace(
        page_id=str(page_id),
        title=str(title),
        page_kind=str(kind),
        params=params,
        source_page_id=source_page_id,
    )


class _PageView:
    """2.0 PageRecord 的只读读取适配：提供旧测试访问的字段名。"""

    def __init__(self, harness, page_id):
        self._harness = harness
        self.page_id = str(page_id)

    @property
    def _record(self):
        return self._harness.service.get_page(self.page_id)

    @property
    def title(self):
        record = self._record
        return record.title if record is not None else ""

    @property
    def page_kind(self):
        record = self._record
        return record.page_kind if record is not None else ""

    @property
    def params(self):
        record = self._record
        if record is None:
            return {}
        params = record.provenance.get("params") if isinstance(record.provenance, dict) else None
        if not isinstance(params, dict):
            params = {}
            if isinstance(record.provenance, dict):
                record.provenance["params"] = params
        return params

    @property
    def source_page_id(self):
        record = self._record
        return record.parent_page_id if record is not None else None

    @property
    def title_overridden(self):
        return self._harness.service.page_title_overridden(self.page_id)

    @property
    def group_id(self):
        return self._harness.service._page_group.get(self.page_id)


class _WorkspaceHarness(QObject):
    """把 2.0 WorkspaceService + 左侧工作区面板包装为页面树测试夹具。"""

    page_closed = pyqtSignal(str)

    def __init__(self, providers):
        super().__init__()
        self.provider_by_kind = {provider.page_kind: provider for provider in providers}
        self._pending_ids = []
        self._fallback_ids = ["p5", "p6", "p7", "p8", "p9"]
        self.env = make_workspace(providers, use_widgets=True)
        self.service = self.env.service
        service = self.service

        def fake_new_id(existing):
            if existing is service._pages:
                if self._pending_ids:
                    return self._pending_ids.pop(0)
                if self._fallback_ids:
                    return self._fallback_ids.pop(0)
                return "id-" + uuid.uuid4().hex[:8]
            return "v-" + uuid.uuid4().hex[:8]

        service._new_id = fake_new_id
        service.register_source(source_id="A", display_name="数据", activate=True)

        self.host = QWidget()
        self.layout = QVBoxLayout(self.host)
        self.host.resize(1100, 720)
        regions = {
            item.region_id: item
            for item in self.env.kernel.contributions(EXT_SHELL_REGIONS)
        }
        context = self.env.workspace_instance.context
        self.left_panel = regions["region.left.pages"].factory(self.host, context)
        self.left_panel.setFixedWidth(300)
        self.grid = regions["region.center.views"].factory(self.host, context)
        self.layout.addWidget(self.left_panel)
        self.layout.addWidget(self.grid)
        self.host.show()
        QApplication.processEvents()

        try:
            context.subscribe(EVENT_WORKSPACE_PAGE_DELETED, self._on_page_deleted)
        except Exception:
            pass

        self._adapters = {}
        self._create("home", "home", "原始视图")
        for page_id, title, parent_id, kind in NESTED:
            self._create(page_id, kind, title, parent=parent_id or HOME_ID)
        service.activate_page("p4")
        QApplication.processEvents()

    def _on_page_deleted(self, payload):
        page_id = payload.get("page_id") if isinstance(payload, dict) else None
        if page_id:
            self.page_closed.emit(str(page_id))

    def _create(self, page_id, kind, title, *, parent=None, params=None, activate=False):
        self._pending_ids.append(str(page_id))
        receipt = self.service.create_page(
            kind,
            source_id="A",
            parent_page_id=parent,
            params=params or {},
            title=title,
            open_view=False,
            activate=activate,
        )
        self.assert_ok(receipt)
        return self.service.get_page(receipt.page_id)

    @staticmethod
    def assert_ok(receipt):
        if not receipt.ok:
            raise AssertionError(f"建页失败：{receipt.code} {receipt.message}")

    def _adapter(self, page_id):
        if page_id is None or self.service.get_page(str(page_id)) is None:
            return None
        page_id = str(page_id)
        adapter = self._adapters.get(page_id)
        if adapter is None:
            adapter = _PageView(self, page_id)
            self._adapters[page_id] = adapter
        return adapter

    @property
    def page_tree(self):
        return self.left_panel.page_tree

    @property
    def current_page_id(self):
        active = self.service.active_page()
        return active.page_id if active is not None else None

    @property
    def page_specs(self):
        return {
            page.page_id: self._adapter(page.page_id)
            for page in self.service.list_pages()
        }

    def page_by_id(self, page_id):
        return self._adapter(page_id)

    def children_titles(self, parent_id):
        titles = []
        for page_id in list(self.service._page_order):
            page = self.service._pages.get(page_id)
            if page is None:
                continue
            if page.parent_page_id == parent_id:
                titles.append(page.title)
        return titles

    def activate_page(self, page_id):
        self.service.activate_page(str(page_id))

    def set_page_title(self, page_id, title):
        self.service.rename_page(str(page_id), str(title))

    def page_auto_title(self, page_id):
        return self.service.page_auto_title(str(page_id))

    def page_title_overridden(self, page_id):
        return self.service.page_title_overridden(str(page_id))

    def restore_page_auto_title(self, page_id):
        return self.service.restore_page_auto_title(str(page_id))

    def refresh_navigation(self):
        self.service._sync_widgets()
        self.page_tree.set_current_page(self.current_page_id)

    def refresh_page_row(self, page_id):
        self.service._sync_widgets()

    def _add(self, spec, *, activate):
        parent = spec.source_page_id
        self._pending_ids.append(str(spec.page_id))
        receipt = self.service.create_page(
            spec.page_kind,
            source_id="A",
            parent_page_id=parent,
            params=dict(spec.params),
            title=spec.title,
            open_view=False,
            activate=bool(activate),
        )
        self.assert_ok(receipt)
        return self._adapter(receipt.page_id)

    def add_page(self, spec):
        return self._add(spec, activate=True)

    def add_page_inactive(self, spec):
        return self._add(spec, activate=False)

    def add_pinned_page(self, spec, activate=False):
        return self._add(spec, activate=activate)

    def delete_page(self, page_id):
        return self.service.delete_page(str(page_id)).ok

    def move_page_within_siblings(self, dragged_id, reference_id, before=True):
        if str(dragged_id) == str(reference_id):
            return False
        if self.page_tree.search_text().strip():
            return False
        receipt = self.service.reorder_page(str(dragged_id), str(reference_id), before=bool(before))
        return bool(receipt.ok)

    # ------------------------------------------------------------ 分组（2.0 扩展方法）
    @property
    def groups(self):
        return self.service.groups()

    def group_by_id(self, group_id):
        return self.service.group_by_id(group_id)

    def create_group(self, title="新建分组", parent_group_id=None):
        return self.service.create_group(title, parent_group_id)

    def rename_group(self, group_id, title):
        return self.service.rename_group(group_id, title)

    def delete_group(self, group_id):
        return self.service.delete_group(group_id)

    def copy_page_to_group(self, page_id, group_id):
        page = self.service.copy_page_to_group(str(page_id), str(group_id))
        return self._adapter(page.page_id) if page is not None else None

    def register_source(self, source_id, display_name, activate=True):
        return self.service.register_source(
            source_id=source_id, display_name=display_name, activate=activate
        )

    def switch_source(self, source_id):
        return self.service.switch_source(source_id)

    def dispose(self):
        try:
            if self.env.workspace_instance.active:
                self.env.workspace_instance.deactivate()
        except Exception:
            pass
        self.host.hide()
        self.host.close()
        self.host.deleteLater()
        QApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        QApplication.processEvents()
        QApplication.processEvents()


def sibling_titles(workspace, parent_id):
    return workspace.children_titles(parent_id)


class _WorkspaceFixture(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        theme.apply_siui_palette()

    def setUp(self):
        providers = [
            SynthPageTypeProvider(
                "home", display_name="主页", icon_name="ic_fluent_cube_regular"
            ),
            SynthPageTypeProvider(
                "axis_integral",
                display_name="轴积分",
                icon_name="ic_fluent_data_trending_filled",
            ),
            SynthPageTypeProvider(
                "slice_dos",
                display_name="切片 DOS",
                icon_name="ic_fluent_table_stack_right_filled",
            ),
            SynthPageTypeProvider(
                "control_panel", display_name="工具页", renameable=False
            ),
        ]
        self.providers = {provider.page_kind: provider for provider in providers}
        self.workspace = _WorkspaceHarness(providers)
        self.addCleanup(self.workspace.dispose)
        self.panel = self.workspace.page_tree
        self.tree = self.panel.tree
        self.activated = []
        self.panel.page_activated.connect(self.activated.append)

    def tearDown(self):
        self.panel._close_editor()

    def item(self, page_id):
        return self.panel._items[page_id]

    def press(self, key):
        self.tree.keyPressEvent(QKeyEvent(QEvent.KeyPress, key, Qt.NoModifier))

    def _click_at(self, position):
        """按下再松开：与 Qt 实际派发顺序一致，按下/松开都会走到视图处理。"""
        self.tree.mousePressEvent(
            QMouseEvent(
                QMouseEvent.MouseButtonPress,
                position,
                Qt.LeftButton,
                Qt.LeftButton,
                Qt.NoModifier,
            )
        )
        self.tree.mouseReleaseEvent(
            QMouseEvent(
                QMouseEvent.MouseButtonRelease,
                position,
                Qt.LeftButton,
                Qt.NoButton,
                Qt.NoModifier,
            )
        )

    def click_arrow(self, page_id):
        """点该行左侧的展开箭头。"""
        rect = self.tree.visualItemRect(self.item(page_id))
        self._click_at(QPoint(rect.left() - 1, rect.center().y()))

    def click_name(self, page_id):
        """点该行的名称区域（箭头右边）。"""
        rect = self.tree.visualItemRect(self.item(page_id))
        self._click_at(QPoint(rect.left() + 20, rect.center().y()))

    def collapse_rows(self):
        """把树收成只剩顶层，等价于逐行点箭头收起。"""
        for page_id in list(self.panel._items):
            self.item(page_id).setExpanded(False)

    def expand_rows(self):
        for page_id in list(self.panel._items):
            self.item(page_id).setExpanded(True)

    def rename_to(self, page_id, text, *, cancelled=False):
        self.assertTrue(self.panel.begin_rename(page_id))
        self.panel._editor.setText(text)
        self.panel._editor._finish(cancelled=cancelled)


class PageTreeStructureTests(_WorkspaceFixture):
    def test_children_follow_the_source_relation(self):
        root = self.tree.topLevelItem(0)
        self.assertEqual(self.tree.item_page_id(root), HOME_ID)
        self.assertEqual(
            [self.tree.item_page_id(root.child(i)) for i in range(root.childCount())],
            ["p1", "p4"],
        )
        first = root.child(0)
        self.assertEqual(
            [self.tree.item_page_id(first.child(i)) for i in range(first.childCount())],
            ["p2"],
        )

    def test_row_order_is_the_tree_order(self):
        self.assertEqual(self.panel.visible_page_ids(), [HOME_ID, "p1", "p2", "p3", "p4"])

    def test_page_type_icons_are_kept(self):
        self.assertFalse(self.item("p2").icon(0).isNull())
        self.assertNotEqual(
            page_icon_name(self.providers["home"].icon_name),
            page_icon_name(self.providers["axis_integral"].icon_name),
        )
        self.assertEqual(
            self.panel._entries["p2"].page_kind,
            self.workspace.page_by_id("p2").page_kind,
        )
        # 页面图标由页型提供者贡献（ext.page_types 可选 icon_name 属性），不再有字面量表。
        self.assertEqual(
            self.panel._entries["p2"].icon_name,
            self.providers["slice_dos"].icon_name,
        )

    def test_long_names_are_not_elided_and_the_tooltip_carries_the_full_name(self):
        long_title = "超长的页面名称：沿能量轴积分得到的费米面（验收页眉排版）"
        self.workspace.set_page_title("p1", long_title)

        self.assertEqual(self.tree.textElideMode(), Qt.ElideNone)
        self.assertEqual(self.tree.horizontalScrollBarPolicy(), Qt.ScrollBarAsNeeded)
        self.assertEqual(self.item("p1").text(0), long_title)
        self.assertIn(long_title, self.item("p1").toolTip(0))
        # 列宽跟内容走，长名称真的能滚到（不是只靠提示）。
        self.assertGreater(self.tree.horizontalScrollBar().maximum(), 0)

    def test_scope_label_is_part_of_the_row_tooltip(self):
        self.workspace.page_by_id("p1").params["data_scope_label"] = "ROI #1"
        self.workspace.refresh_page_row("p1")
        self.assertIn("ROI #1", self.item("p1").toolTip(0))


class PageTreeClickTests(_WorkspaceFixture):
    def test_clicking_the_arrow_toggles_expansion_without_switching_page(self):
        self.workspace.activate_page("p4")
        self.assertTrue(self.item("p1").isExpanded())

        self.click_arrow("p1")

        self.assertFalse(self.item("p1").isExpanded())
        self.assertEqual(self.activated, [])
        self.assertEqual(self.workspace.current_page_id, "p4")

        self.click_arrow("p1")
        self.assertTrue(self.item("p1").isExpanded())
        self.assertEqual(self.activated, [])

    def test_clicking_the_arrow_keeps_the_selected_row(self):
        self.tree.setCurrentItem(self.item("p4"))
        self.click_arrow("p1")
        self.assertIs(self.tree.currentItem(), self.item("p4"))

    def test_clicking_the_name_activates_the_page(self):
        self.click_name("p2")
        self.assertEqual(self.activated, ["p2"])
        self.assertEqual(self.workspace.current_page_id, "p2")

    def test_clicking_a_leaf_row_activates_it(self):
        self.click_name("p4")
        self.assertEqual(self.activated, ["p4"])


class PageTreeKeyboardTests(_WorkspaceFixture):
    def test_enter_switches_page_and_arrows_do_not(self):
        self.tree.setCurrentItem(self.item("p1"))
        self.press(Qt.Key_Down)
        self.assertEqual(self.activated, [])
        self.assertEqual(self.tree.item_page_id(self.tree.currentItem()), "p2")

        self.press(Qt.Key_Return)
        self.assertEqual(self.activated, ["p2"])
        self.assertEqual(self.workspace.current_page_id, "p2")

    def test_left_and_right_only_collapse_and_expand(self):
        self.tree.setCurrentItem(self.item("p1"))
        self.press(Qt.Key_Left)
        self.assertFalse(self.item("p1").isExpanded())
        self.assertEqual(self.activated, [])

        self.press(Qt.Key_Right)
        self.assertTrue(self.item("p1").isExpanded())
        self.assertEqual(self.activated, [])

    def test_arrows_on_a_leaf_change_nothing(self):
        self.tree.setCurrentItem(self.item("p4"))
        before = self.workspace.current_page_id
        self.press(Qt.Key_Left)
        self.press(Qt.Key_Right)
        self.assertEqual(self.activated, [])
        self.assertEqual(self.workspace.current_page_id, before)

    def test_delete_directly_removes_the_selected_branch(self):
        requested = []
        self.panel.delete_requested.connect(requested.append)
        self.tree.setCurrentItem(self.item("p2"))

        self.press(Qt.Key_Delete)

        self.assertEqual(requested, ["p2"])
        self.assertNotIn("p2", self.workspace.page_specs)
        self.assertNotIn("p3", self.workspace.page_specs)

    def test_f2_opens_the_inline_editor(self):
        self.tree.setCurrentItem(self.item("p2"))
        self.press(Qt.Key_F2)
        self.assertTrue(self.panel.is_renaming("p2"))

    def test_typing_in_the_editor_is_not_taken_as_a_shortcut(self):
        self.panel.begin_rename("p2")
        editor = self.panel._editor
        editor.setText("B2")
        # Delete 在编辑框里是删字符，不该冒泡成删除页面请求。
        requested = []
        self.panel.delete_requested.connect(requested.append)
        editor.keyPressEvent(QKeyEvent(QEvent.KeyPress, Qt.Key_Delete, Qt.NoModifier))
        self.assertEqual(requested, [])


class PageTreeExpansionTests(_WorkspaceFixture):
    def test_expansion_state_survives_a_rebuild(self):
        self.item("p1").setExpanded(False)
        self.workspace.set_page_title("p4", "改名后重建")

        self.assertFalse(self.item("p1").isExpanded())
        self.assertEqual(self.item("p4").text(0), "改名后重建")

    def test_new_page_expands_ancestors_and_is_located(self):
        self.collapse_rows()
        self.assertFalse(self.item("p1").isExpanded())

        self.workspace.add_page(
            page_spec("p5", "新页面", "axis_integral", source_page_id="p1")
        )

        self.assertTrue(self.item("p1").isExpanded())
        self.assertIs(self.tree.currentItem(), self.item("p5"))

    def test_expanding_every_row_survives_a_rebuild(self):
        self.collapse_rows()
        self.expand_rows()

        self.workspace.refresh_navigation()

        self.assertTrue(self.item("p2").isExpanded())

    def test_deleting_a_page_does_not_resurrect_its_expansion(self):
        self.collapse_rows()
        self.workspace.delete_page("p2")

        self.assertNotIn("p2", self.panel._items)
        self.assertNotIn("p2", self.panel._expanded_ids)


class PageTreeMultiSelectionTests(_WorkspaceFixture):
    def name_position(self, page_id):
        rect = self.tree.visualItemRect(self.item(page_id))
        return QPoint(rect.left() + 20, rect.center().y())

    def click(self, page_id, modifiers=Qt.NoModifier):
        QTest.mouseClick(self.tree.viewport(), Qt.LeftButton, modifiers, self.name_position(page_id))

    def drag_blank(self, first_id, last_id, modifiers=Qt.NoModifier):
        first = self.tree.visualItemRect(self.item(first_id))
        last = self.tree.visualItemRect(self.item(last_id))
        x = self.tree.viewport().width() - 8
        start, end = QPoint(x, first.top() + 2), QPoint(x - 12, last.bottom() - 2)
        for event_type, position, button, buttons in (
            (QEvent.MouseButtonPress, start, Qt.LeftButton, Qt.LeftButton),
            (QEvent.MouseMove, end, Qt.NoButton, Qt.LeftButton),
        ):
            QApplication.sendEvent(self.tree.viewport(), QMouseEvent(event_type, position, button, buttons, modifiers))
        self.assertTrue(self.tree._rubber_band.isVisible())
        QApplication.sendEvent(
            self.tree.viewport(),
            QMouseEvent(QEvent.MouseButtonRelease, end, Qt.LeftButton, Qt.NoButton, modifiers),
        )
        self.assertFalse(self.tree._rubber_band.isVisible())

    def test_blank_drag_selects_rows_without_activating_them(self):
        before = self.workspace.current_page_id
        self.drag_blank("p2", "p4")
        self.assertEqual(self.tree.selected_page_ids(), ["p2", "p3", "p4"])
        self.assertEqual(self.activated, [])
        self.assertEqual(self.workspace.current_page_id, before)

    def test_blank_drag_then_delete_emits_batch_and_removes_descendants_once(self):
        requested, closed = [], []
        self.panel.pages_delete_requested.connect(requested.append)
        self.workspace.page_closed.connect(closed.append)
        self.drag_blank("p2", "p4")
        QTest.keyClick(self.tree, Qt.Key_Delete)
        self.assertEqual(requested, [["p2", "p3", "p4"]])
        self.assertEqual(set(self.workspace.page_specs), {HOME_ID, "p1"})
        self.assertCountEqual(closed, ["p2", "p3", "p4"])

    def test_ctrl_click_adds_and_removes_without_switching_page(self):
        self.click("p2")
        self.activated.clear()
        self.click("p4", Qt.ControlModifier)
        self.assertEqual(self.tree.selected_page_ids(), ["p2", "p4"])
        self.assertEqual(self.activated, [])
        self.assertEqual(self.workspace.current_page_id, "p2")
        self.click("p2", Qt.ControlModifier)
        self.assertEqual(self.tree.selected_page_ids(), ["p4"])
        self.assertEqual(self.activated, [])

    def test_shift_click_selects_a_range_without_switching_page(self):
        self.click("p1")
        self.activated.clear()
        self.click("p4", Qt.ShiftModifier)
        self.assertEqual(self.tree.selected_page_ids(), ["p1", "p2", "p3", "p4"])
        self.assertEqual(self.activated, [])
        self.assertEqual(self.workspace.current_page_id, "p1")

    def test_ctrl_blank_drag_adds_to_existing_selection(self):
        self.click("p1")
        self.activated.clear()
        self.drag_blank("p3", "p4", Qt.ControlModifier)
        self.assertEqual(self.tree.selected_page_ids(), ["p1", "p3", "p4"])
        self.assertEqual(self.activated, [])

    def test_right_click_on_selection_keeps_the_batch_and_deletes_from_menu(self):
        self.drag_blank("p2", "p4")
        captured = []

        def execute(menu, _pos):
            captured.append((self.tree.selected_page_ids(), [action.text() for action in menu.actions()]))
            menu.actions()[-1].trigger()

        position = self.name_position("p3")
        QTest.mouseClick(self.tree.viewport(), Qt.RightButton, Qt.NoModifier, position)
        with patch.object(QMenu, "exec_", new=execute):
            self.tree.customContextMenuRequested.emit(position)
        self.assertEqual(captured[0][0], ["p2", "p3", "p4"])
        self.assertIn("删除选中的 3 个页面", captured[0][1])
        self.assertEqual(set(self.workspace.page_specs), {HOME_ID, "p1"})

    def test_right_click_unselected_row_replaces_the_batch(self):
        self.drag_blank("p2", "p4")
        position = self.name_position("p1")
        QTest.mouseClick(self.tree.viewport(), Qt.RightButton, Qt.NoModifier, position)
        with patch.object(QMenu, "exec_", return_value=None):
            self.tree.customContextMenuRequested.emit(position)
        self.assertEqual(self.tree.selected_page_ids(), ["p1"])
        self.assertEqual(self.activated, [])

    def test_rebuild_and_refresh_keep_selection_and_focused_row(self):
        self.click("p2")
        self.click("p4", Qt.ControlModifier)
        self.workspace.set_page_title("p1", "重新构建")
        self.assertEqual(self.tree.selected_page_ids(), ["p2", "p4"])
        self.assertEqual(self.tree.item_page_id(self.tree.currentItem()), "p4")
        self.workspace.refresh_navigation()
        self.assertEqual(self.tree.selected_page_ids(), ["p2", "p4"])

    def test_inactive_page_keeps_existing_selection_focus_and_delete_target(self):
        self.click("p2")
        self.click("p4", Qt.ControlModifier)
        self.workspace.add_page_inactive(
            page_spec("p5", "后台结果", "axis_integral", source_page_id=HOME_ID)
        )
        self.assertEqual(self.tree.selected_page_ids(), ["p2", "p4"])
        self.assertEqual(self.tree.item_page_id(self.tree.currentItem()), "p4")
        self.assertEqual(self.workspace.current_page_id, "p2")
        QTest.keyClick(self.tree, Qt.Key_Delete)
        self.assertEqual(set(self.workspace.page_specs), {HOME_ID, "p1", "p5"})

    def test_inactive_page_keeps_the_search_query_and_selection(self):
        self.click("p2")
        self.panel.search_edit.setText("B 组")
        self.workspace.add_page_inactive(
            page_spec("p5", "后台结果", "axis_integral", source_page_id=HOME_ID)
        )
        self.assertEqual(self.panel.search_text(), "B 组")
        self.assertEqual(self.panel.visible_page_ids(), [HOME_ID, "p1", "p2"])
        self.assertEqual(self.tree.selected_page_ids(), ["p2"])
        self.assertEqual(self.tree.item_page_id(self.tree.currentItem()), "p2")
        self.assertEqual(self.workspace.current_page_id, "p2")

    def test_activating_another_page_replaces_the_batch_selection(self):
        self.drag_blank("p2", "p4")
        self.workspace.activate_page("p1")
        self.assertEqual(self.tree.selected_page_ids(), ["p1"])
        self.assertEqual(self.workspace.current_page_id, "p1")

    def test_filter_prunes_hidden_selection_and_delete_keeps_hidden_pages(self):
        self.click("p2")
        self.click("p4", Qt.ControlModifier)
        self.panel.search_edit.setText("B 组")
        self.assertFalse(self.item("p4").isSelected())
        self.assertEqual(self.tree.selected_page_ids(), ["p2"])
        QTest.keyClick(self.tree, Qt.Key_Delete)
        self.assertIn("p4", self.workspace.page_specs)

    def test_collapsing_a_branch_prunes_selected_descendants(self):
        self.drag_blank("p2", "p4")
        self.click_arrow("p1")
        self.assertFalse(self.item("p2").isSelected())
        self.assertFalse(self.item("p3").isSelected())
        self.assertEqual(self.tree.selected_page_ids(), ["p4"])
        QTest.keyClick(self.tree, Qt.Key_Delete)
        self.assertIn("p2", self.workspace.page_specs)

    def test_rubber_band_ignores_rows_in_collapsed_branches(self):
        self.item("p1").setExpanded(False)
        self.drag_blank("p1", "p4")
        self.assertEqual(self.tree.selected_page_ids(), ["p1", "p4"])
        self.assertFalse(self.item("p2").isSelected())
        self.assertFalse(self.item("p3").isSelected())

    def test_protected_page_is_excluded_from_the_batch_signal(self):
        requested = []
        self.panel.pages_delete_requested.connect(requested.append)
        self.drag_blank(HOME_ID, "p4")
        QTest.keyClick(self.tree, Qt.Key_Delete)
        self.assertEqual(requested, [["p1", "p2", "p3", "p4"]])
        self.assertEqual(set(self.workspace.page_specs), {HOME_ID})

    def test_clicking_blank_deselects_and_delete_does_nothing(self):
        self.click("p2")
        QTest.mouseClick(self.tree.viewport(), Qt.LeftButton, Qt.NoModifier, QPoint(10, self.tree.viewport().height() - 10))
        QTest.keyClick(self.tree, Qt.Key_Delete)
        self.assertEqual(self.tree.selected_page_ids(), [])
        self.assertIn("p2", self.workspace.page_specs)

    def test_dragging_a_name_passes_to_qt_for_sibling_sorting(self):
        start, end = self.name_position("p1"), self.name_position("p4")
        QTest.mousePress(self.tree.viewport(), Qt.LeftButton, Qt.NoModifier, start)
        with patch.object(QTreeWidget, "mouseMoveEvent") as qt_move:
            QApplication.sendEvent(
                self.tree.viewport(),
                QMouseEvent(QEvent.MouseMove, end, Qt.NoButton, Qt.LeftButton, Qt.NoModifier),
            )
        QTest.mouseRelease(self.tree.viewport(), Qt.LeftButton, Qt.NoModifier, end)
        qt_move.assert_called_once()
        self.assertFalse(self.tree._rubber_band.isVisible())
        self.assertIsNone(self.tree._rubber_origin)


class PageTreeHasNoResultCreationEntryTests(_WorkspaceFixture):
    """分析入口在视图右键：页面树不再提供「创建结果页 / 处理分析」子菜单。"""

    def capture_menu(self, handler, position):
        captured = []

        def execute(menu, _pos):
            captured.append(menu)

        with patch.object(QMenu, "exec_", new=execute):
            handler(position)
        self.assertEqual(len(captured), 1)
        return captured[0]

    def test_source_and_group_copy_menus_do_not_offer_result_creation(self):
        group = self.workspace.create_group("常用")
        copied = self.workspace.copy_page_to_group("p2", group.group_id)
        source_menu = self.capture_menu(
            self.panel._on_context_menu,
            self.tree.visualItemRect(self.item("p1")).center(),
        )
        group_menu = self.capture_menu(
            self.panel._on_group_context_menu,
            self.panel.group_tree.visualItemRect(
                self.panel._group_items[copied.page_id]
            ).center(),
        )

        for menu in (source_menu, group_menu):
            labels = [action.text() for action in menu.actions()]
            self.assertNotIn("创建结果页", labels)
            self.assertNotIn("处理分析", labels)
            self.assertIn("复制页面", labels)
            self.assertTrue(all(action.menu() is None for action in menu.actions()))


class PageTreeSearchTests(_WorkspaceFixture):
    def test_search_shows_matches_and_their_ancestors_only(self):
        self.panel.search_edit.setText("B 组")

        self.assertEqual(self.panel.entry_titles(), ["原始视图", "A 组", "B 组"])
        self.assertEqual(self.panel.visible_page_ids(), [HOME_ID, "p1", "p2"])
        self.assertFalse(self.panel.empty_label.isVisible())

    def test_search_is_case_insensitive_and_matches_inside_the_name(self):
        self.workspace.set_page_title("p4", "Fermi Surface")
        self.panel.search_edit.setText("fermi")
        self.assertIn("Fermi Surface", self.panel.entry_titles())

    def test_search_expands_the_path_temporarily(self):
        self.collapse_rows()

        self.panel.search_edit.setText("B 组")

        self.assertTrue(self.item("p1").isExpanded())

    def test_clearing_search_restores_the_previous_expansion(self):
        self.collapse_rows()
        self.panel.search_edit.setText("B 组")
        self.assertTrue(self.item("p1").isExpanded())

        self.panel.search_edit.clear()

        self.assertFalse(self.item("p1").isExpanded())

    def test_no_match_shows_the_hint_and_keeps_the_current_page(self):
        before = self.workspace.current_page_id

        self.panel.search_edit.setText("没有这个页面")

        self.assertEqual(self.panel.entry_titles(), [])
        self.assertTrue(self.panel.empty_label.isVisible())
        self.assertEqual(self.workspace.current_page_id, before)

    def test_activating_a_page_hidden_by_the_search_clears_the_search(self):
        self.panel.search_edit.setText("B 组")
        self.assertTrue(self.item("p4").isHidden())

        self.workspace.activate_page("p4")

        self.assertEqual(self.panel.search_text(), "")
        self.assertFalse(self.item("p4").isHidden())
        self.assertIs(self.tree.currentItem(), self.item("p4"))

    def test_revealing_a_page_clears_the_search_and_expands_its_ancestors(self):
        self.workspace.activate_page("p2")
        self.collapse_rows()
        self.panel.search_edit.setText("D 组")

        self.panel.reveal_page("p2")

        self.assertEqual(self.panel.search_text(), "")
        self.assertTrue(self.item("p1").isExpanded())
        self.assertIs(self.tree.currentItem(), self.item("p2"))

    def test_sorting_is_disabled_while_searching(self):
        self.assertTrue(self.tree.dragEnabled())

        self.panel.search_edit.setText("B 组")

        self.assertFalse(self.tree.dragEnabled())
        self.assertFalse(self.tree.acceptDrops())
        self.assertFalse(self.workspace.move_page_within_siblings("p4", "p1", True))

        self.panel.search_edit.clear()
        self.assertTrue(self.tree.dragEnabled())

    def test_search_does_not_rewrite_the_real_page_records(self):
        before = sorted(self.workspace.page_specs)
        self.panel.search_edit.setText("B 组")
        self.assertEqual(sorted(self.workspace.page_specs), before)


class PageTreeReorderTests(_WorkspaceFixture):
    def test_same_parent_drops_are_accepted_at_every_indicator_position(self):
        root = self.tree.topLevelItem(0)
        dragged, target = root.child(0), root.child(1)

        for position, before in (
            (QAbstractItemView.AboveItem, True),
            (QAbstractItemView.BelowItem, False),
            (QAbstractItemView.OnItem, True),
        ):
            with self.subTest(position=position):
                self.assertEqual(
                    self.tree.resolve_drop(dragged, target, position),
                    ("p1", "p4", before),
                )

    def test_cross_parent_drops_are_rejected(self):
        for dragged, target in (("p2", "p4"), ("p4", "p2")):
            with self.subTest(dragged=dragged, target=target):
                self.assertIsNone(
                    self.tree.resolve_drop(
                        self.item(dragged), self.item(target), QAbstractItemView.AboveItem
                    )
                )

    def test_dropping_onto_itself_or_empty_space_is_rejected(self):
        self.assertIsNone(
            self.tree.resolve_drop(
                self.item("p2"), self.item("p2"), QAbstractItemView.AboveItem
            )
        )
        self.assertIsNone(
            self.tree.resolve_drop(
                self.item("p2"), self.item("p4"), QAbstractItemView.OnViewport
            )
        )

    def test_drop_reorders_after_qt_finishes_source_cleanup(self):
        self.tree._dragged_item = self.item("p4")
        target = self.item("p1")
        event = QDropEvent(
            self.tree.visualItemRect(target).center(),
            Qt.MoveAction,
            QMimeData(),
            Qt.LeftButton,
            Qt.NoModifier,
        )

        self.tree.dropEvent(event)
        self.assertTrue(event.isAccepted())

        dragged = self.item("p4")
        parent = dragged.parent() or self.tree.invisibleRootItem()
        parent.takeChild(parent.indexOfChild(dragged))
        self.assertNotIn("p4", self.panel.visible_page_ids())

        QTest.qWait(20)

        self.assertEqual(
            self.panel.visible_page_ids(), [HOME_ID, "p4", "p1", "p2", "p3"]
        )
        self.assertEqual(sibling_titles(self.workspace, HOME_ID), ["D 组", "A 组"])
        self.assertCountEqual(
            self.workspace.page_specs, [HOME_ID, "p1", "p2", "p3", "p4"]
        )

    def test_reordering_moves_only_the_target_sibling_group(self):
        self.assertEqual(sibling_titles(self.workspace, HOME_ID), ["A 组", "D 组"])
        self.assertEqual(sibling_titles(self.workspace, "p1"), ["B 组"])

        self.assertTrue(self.workspace.move_page_within_siblings("p4", "p1", True))

        self.assertEqual(sibling_titles(self.workspace, HOME_ID), ["D 组", "A 组"])
        self.assertEqual(sibling_titles(self.workspace, "p1"), ["B 组"])
        self.assertEqual(sibling_titles(self.workspace, "p2"), ["C 组"])

    def test_reordering_to_the_end_of_a_group(self):
        self.workspace.add_page(
            page_spec("p5", "E 组", "axis_integral", source_page_id=HOME_ID)
        )

        self.assertTrue(self.workspace.move_page_within_siblings("p1", "p5", False))

        self.assertEqual(sibling_titles(self.workspace, HOME_ID), ["D 组", "E 组", "A 组"])

    def test_deep_siblings_can_be_reordered_without_touching_the_top_level(self):
        self.workspace.add_page(
            page_spec("p6", "F 组", "axis_integral", source_page_id="p2")
        )

        self.assertTrue(self.workspace.move_page_within_siblings("p6", "p3", True))

        self.assertEqual(sibling_titles(self.workspace, "p2"), ["F 组", "C 组"])
        self.assertEqual(sibling_titles(self.workspace, HOME_ID), ["A 组", "D 组"])

    def test_home_cannot_be_reordered(self):
        self.assertFalse(self.workspace.move_page_within_siblings("p4", HOME_ID, True))
        self.assertFalse(self.workspace.move_page_within_siblings(HOME_ID, "p4", True))
        self.assertEqual(sibling_titles(self.workspace, HOME_ID), ["A 组", "D 组"])


class PageTreeRenameTests(_WorkspaceFixture):
    def test_enter_commits_a_trimmed_chinese_name(self):
        self.rename_to("p2", "  费米面切面  ")

        self.assertEqual(self.workspace.page_by_id("p2").title, "费米面切面")
        self.assertIn("费米面切面", self.panel.entry_titles())
        self.assertFalse(self.panel.is_renaming())

    def test_escape_cancels_the_edit(self):
        self.rename_to("p2", "不要保存", cancelled=True)

        self.assertEqual(self.workspace.page_by_id("p2").title, "B 组")
        self.assertFalse(self.panel.is_renaming())

    def test_blank_input_restores_the_original_name(self):
        self.rename_to("p2", "   ")

        self.assertEqual(self.workspace.page_by_id("p2").title, "B 组")

    def test_duplicate_names_get_a_number_suffix(self):
        self.rename_to("p2", "D 组")

        self.assertEqual(self.workspace.page_by_id("p2").title, "D 组_2")

    def test_renaming_keeps_identity_parameters_and_source_link(self):
        page = self.workspace.page_by_id("p2")
        page.params["low"] = 3
        before = (page.page_id, dict(page.params), page.source_page_id, page.page_kind)

        self.rename_to("p2", "改名")

        self.assertEqual(
            (page.page_id, dict(page.params), page.source_page_id, page.page_kind), before
        )

    def test_main_page_can_be_renamed_from_the_tree(self):
        self.rename_to(HOME_ID, "我的主页")

        self.assertEqual(self.workspace.page_by_id(HOME_ID).title, "我的主页")
        self.assertTrue(self.workspace.page_by_id(HOME_ID).title_overridden)

    def test_tool_pages_and_missing_pages_cannot_be_renamed(self):
        self.workspace.add_pinned_page(page_spec("tools", "工具页", "control_panel"))

        self.assertFalse(self.panel.begin_rename("tools"))
        self.assertFalse(self.panel.begin_rename("没有这个页面"))

    def test_starting_a_second_edit_closes_the_first(self):
        self.panel.begin_rename("p2")
        first = self.panel._editor

        self.panel.begin_rename("p4")

        self.assertIsNot(self.panel._editor, first)
        self.assertTrue(self.panel.is_renaming("p4"))
        self.assertFalse(self.panel.is_renaming("p2"))

    def test_restore_auto_name_request_is_forwarded(self):
        requested = []
        self.panel.restore_name_requested.connect(requested.append)

        self.panel.restore_name_requested.emit("p2")

        self.assertEqual(requested, ["p2"])

    def test_restore_name_requested_restores_auto_name_and_clears_override(self):
        self.rename_to("p2", "费米面切面")
        self.assertEqual(self.workspace.page_by_id("p2").title, "费米面切面")
        self.assertTrue(self.workspace.page_title_overridden("p2"))
        self.assertEqual(self.workspace.page_auto_title("p2"), "B 组")

        self.panel.restore_name_requested.emit("p2")

        self.assertEqual(self.workspace.page_by_id("p2").title, "B 组")
        self.assertFalse(self.workspace.page_title_overridden("p2"))
        self.assertFalse(self.workspace.page_by_id("p2").title_overridden)
        self.assertEqual(self.item("p2").text(0), "B 组")
        self.assertEqual(self.workspace.page_auto_title("p2"), "B 组")

    def test_restore_auto_name_dedupes_against_another_page(self):
        self.rename_to("p2", "临时名字")
        self.rename_to("p4", "B 组")
        self.assertEqual(self.workspace.page_by_id("p4").title, "B 组")

        self.panel.restore_name_requested.emit("p2")

        self.assertEqual(self.workspace.page_by_id("p2").title, "B 组_2")
        self.assertFalse(self.workspace.page_title_overridden("p2"))
        self.assertEqual(self.item("p2").text(0), "B 组_2")

    def test_restoring_an_unrenamed_page_is_idempotent(self):
        original = self.workspace.page_by_id("p2").title
        self.assertFalse(self.workspace.page_title_overridden("p2"))

        for _ in range(2):
            self.panel.restore_name_requested.emit("p2")
            self.assertEqual(self.workspace.page_by_id("p2").title, original)
            self.assertFalse(self.workspace.page_title_overridden("p2"))
            self.assertEqual(self.workspace.page_auto_title("p2"), original)

    def test_context_menu_restore_action_restores_the_auto_name(self):
        self.tree.setCurrentItem(self.item("p2"))
        self.rename_to("p2", "右键改名")
        triggered = []

        def execute(menu, _pos):
            action = next(a for a in menu.actions() if a.text() == "恢复自动名称")
            triggered.append(action.isEnabled())
            action.trigger()

        position = self.tree.visualItemRect(self.item("p2")).center()
        with patch.object(QMenu, "exec_", new=execute):
            self.panel._on_context_menu(position)

        self.assertEqual(triggered, [True])
        self.assertEqual(self.workspace.page_by_id("p2").title, "B 组")
        self.assertFalse(self.workspace.page_title_overridden("p2"))

    def test_create_and_delete_manage_auto_title_records(self):
        created = self.workspace.add_page(
            page_spec("p5", "新页面", "axis_integral", source_page_id=HOME_ID)
        )
        self.assertEqual(self.workspace.page_auto_title("p5"), "新页面")
        self.assertFalse(self.workspace.page_title_overridden("p5"))
        self.rename_to("p5", "手改页面")
        self.assertTrue(self.workspace.page_title_overridden("p5"))
        self.workspace.delete_page("p5")
        self.assertIsNone(self.workspace.page_auto_title("p5"))
        self.assertFalse(self.workspace.page_title_overridden("p5"))

    def test_delete_cascade_clears_title_records(self):
        self.rename_to("p2", "改名二")
        self.assertEqual(self.workspace.page_auto_title("p3"), "C 组")
        self.workspace.delete_page("p2")
        self.assertIsNone(self.workspace.page_auto_title("p2"))
        self.assertIsNone(self.workspace.page_auto_title("p3"))
        self.assertFalse(self.workspace.page_title_overridden("p2"))
        self.assertFalse(self.workspace.page_title_overridden("p3"))


class PageGroupTests(_WorkspaceFixture):
    def test_new_group_button_uses_the_folder_add_icon(self):
        button = self.panel.new_group_button

        self.assertEqual(button.text(), "")
        self.assertEqual(button.property("fluentIconName"), "ic_fluent_folder_add_regular")
        self.assertEqual(button.iconSize(), QSize(20, 20))
        self.assertEqual(button.size(), QSize(24, 24))
        self.assertFalse(button.icon().isNull())
        self.assertTrue(button.property("raisedButton"))
        self.assertTrue(button.property("fluentIconRelief"))
        self.assertIn("qlineargradient", self.panel.styleSheet())
        self.assertEqual(button.toolTip(), "新建分组")

    def test_new_group_button_creates_a_separate_area_without_changing_the_source_tree(self):
        before = self.panel.visible_page_ids()
        with patch(
            "PyQt5.QtWidgets.QInputDialog.getText",
            return_value=("常用页面", True),
        ):
            self.panel.new_group_button.click()

        self.assertEqual(self.panel.visible_page_ids(), before)
        self.assertEqual(self.panel.group_tree.topLevelItemCount(), 1)
        self.assertEqual(self.panel.group_tree.topLevelItem(0).text(0), "常用页面")
        self.assertEqual(self.panel.group_page_ids(self.workspace.groups[0].group_id), [])

    def test_group_context_menu_creates_a_nested_group(self):
        parent = self.workspace.create_group("父分组")
        parent_item = self.panel._group_headers[parent.group_id]

        def execute(menu, _pos):
            action = next(action for action in menu.actions() if action.text() == "新建子分组")
            action.trigger()

        with patch(
            "PyQt5.QtWidgets.QInputDialog.getText",
            return_value=("子分组", True),
        ), patch.object(QMenu, "exec_", new=execute):
            self.panel._on_group_context_menu(
                self.panel.group_tree.visualItemRect(parent_item).center()
            )

        child = self.workspace.groups[-1]
        self.assertEqual(child.parent_group_id, parent.group_id)
        child_item = self.panel._group_headers[child.group_id]
        self.assertIs(child_item.parent(), self.panel._group_headers[parent.group_id])
        self.assertEqual(self.panel.group_tree.item_group_id(child_item), child.group_id)
        self.assertTrue(self.panel._group_headers[parent.group_id].isExpanded())

    def test_nested_group_accepts_copies_and_survives_source_switching(self):
        parent = self.workspace.create_group("父分组")
        child = self.workspace.create_group("子分组", parent.group_id)
        copied = self.workspace.copy_page_to_group("p2", child.group_id)

        self.tree._dragged_item = self.item("p4")
        child_item = self.panel._group_headers[child.group_id]
        self.assertEqual(
            self.panel.group_tree.resolve_drop(self.tree, child_item),
            ("p4", child.group_id),
        )
        self.tree._dragged_item = None
        self.assertEqual(self.panel.group_page_ids(child.group_id), [copied.page_id])
        self.assertIs(self.panel._group_items[copied.page_id].parent(), child_item)

        self.assertTrue(self.workspace.register_source("B", "乙").ok)
        self.assertTrue(self.workspace.switch_source("B").ok)
        self.assertIs(self.workspace.page_by_id(copied.page_id), copied)
        self.assertEqual(self.workspace.group_by_id(child.group_id).parent_group_id, parent.group_id)
        self.assertEqual(self.panel.group_page_ids(child.group_id), [copied.page_id])
        self.assertTrue(self.workspace.switch_source("A").ok)
        self.assertIn("p2", self.panel._items)

    def test_deleting_a_parent_group_removes_its_whole_nested_branch(self):
        parent = self.workspace.create_group("父分组")
        child = self.workspace.create_group("子分组", parent.group_id)
        grandchild = self.workspace.create_group("孙分组", child.group_id)
        other = self.workspace.create_group("其他分组")
        removed = self.workspace.copy_page_to_group("p2", grandchild.group_id)
        kept = self.workspace.copy_page_to_group("p4", other.group_id)

        self.assertTrue(self.workspace.delete_group(parent.group_id))

        self.assertEqual(self.workspace.groups, (other,))
        self.assertNotIn(removed.page_id, self.workspace.page_specs)
        self.assertIn(kept.page_id, self.workspace.page_specs)
        self.assertIn("p2", self.workspace.page_specs)
        self.assertEqual(self.panel.group_page_ids(other.group_id), [kept.page_id])
        self.assertEqual(self.panel.group_tree.topLevelItemCount(), 1)

    def test_copy_creates_an_independent_page_and_keeps_the_original_in_the_tree(self):
        group = self.workspace.create_group("收藏")
        original = self.workspace.page_by_id("p2")
        original.params["nested"] = {"value": 1}
        original_pages = set(self.workspace.page_specs)

        copied = self.workspace.copy_page_to_group("p2", group.group_id)

        self.assertIsNot(copied, original)
        self.assertNotEqual(copied.page_id, original.page_id)
        self.assertEqual(copied.group_id, group.group_id)
        self.assertIsNone(original.group_id)
        self.assertEqual(original.title, "B 组")
        self.assertEqual(copied.title, "B 组 副本")
        self.assertIn("p2", self.panel._items)
        self.assertNotIn(copied.page_id, self.panel._items)
        self.assertEqual(self.panel.group_page_ids(group.group_id), [copied.page_id])
        self.assertEqual(self.workspace.current_page_id, copied.page_id)
        self.assertEqual(set(self.workspace.page_specs), original_pages | {copied.page_id})
        copied.params["nested"]["value"] = 2
        self.assertEqual(original.params["nested"]["value"], 1)

    def test_ctrl_c_and_ctrl_v_copy_the_page_into_the_target_group(self):
        group = self.workspace.create_group("快捷分组")
        self.tree.setCurrentItem(self.item("p2"))
        self.tree.keyPressEvent(
            QKeyEvent(QEvent.KeyPress, Qt.Key_C, Qt.ControlModifier)
        )
        header = self.panel._group_headers[group.group_id]
        self.panel.group_tree.setCurrentItem(header)

        self.panel.group_tree.keyPressEvent(
            QKeyEvent(QEvent.KeyPress, Qt.Key_V, Qt.ControlModifier)
        )

        copied_ids = self.panel.group_page_ids(group.group_id)
        self.assertEqual(len(copied_ids), 1)
        self.assertIn("p2", self.panel.visible_page_ids())
        self.assertNotEqual(copied_ids[0], "p2")

    def test_dropping_a_source_page_copies_instead_of_moving_it(self):
        group = self.workspace.create_group("拖放分组")
        self.tree._dragged_item = self.item("p4")
        header = self.panel._group_headers[group.group_id]
        event = QDropEvent(
            self.panel.group_tree.visualItemRect(header).center(),
            Qt.CopyAction,
            QMimeData(),
            Qt.LeftButton,
            Qt.NoModifier,
        )

        with patch.object(QDropEvent, "source", return_value=self.tree):
            self.panel.group_tree.dropEvent(event)
        QTest.qWait(20)
        self.tree._dragged_item = None

        self.assertTrue(event.isAccepted())
        copied_ids = self.panel.group_page_ids(group.group_id)
        self.assertEqual(len(copied_ids), 1)
        self.assertIn("p4", self.panel.visible_page_ids())
        self.assertEqual(self.workspace.page_by_id(copied_ids[0]).source_page_id, HOME_ID)

    def test_deleting_the_original_does_not_delete_its_group_copy(self):
        group = self.workspace.create_group()
        copied = self.workspace.copy_page_to_group("p2", group.group_id)

        self.workspace.delete_page("p2")

        self.assertNotIn("p2", self.workspace.page_specs)
        self.assertIn(copied.page_id, self.workspace.page_specs)
        self.assertEqual(self.panel.group_page_ids(group.group_id), [copied.page_id])

    def test_groups_and_copies_stay_global_across_source_state_roundtrip(self):
        group = self.workspace.create_group("全局分组")
        copied = self.workspace.copy_page_to_group("p1", group.group_id)
        self.assertTrue(self.workspace.register_source("B", "乙").ok)
        self.assertEqual(tuple(self.workspace.service.list_pages("B")), ())
        self.assertTrue(self.workspace.switch_source("B").ok)
        self.assertIs(self.workspace.page_by_id(copied.page_id), copied)
        self.assertNotIn("p1", self.panel._items)
        self.assertEqual([item.title for item in self.workspace.groups], ["全局分组"])
        self.assertTrue(self.workspace.switch_source("A").ok)
        self.assertEqual(
            self.panel.group_page_ids(group.group_id), [copied.page_id]
        )
        self.assertIn("p1", self.panel._items)
        self.assertNotIn(copied.page_id, self.panel._items)

    def test_renaming_and_deleting_a_group_only_removes_its_copies(self):
        group = self.workspace.create_group("旧名称")
        copied = self.workspace.copy_page_to_group("p4", group.group_id)
        closed = []
        self.workspace.page_closed.connect(closed.append)

        self.assertEqual(self.workspace.rename_group(group.group_id, "  新名称  "), "新名称")
        self.assertTrue(self.workspace.delete_group(group.group_id))

        self.assertEqual(self.workspace.groups, ())
        self.assertIn("p4", self.workspace.page_specs)
        self.assertNotIn(copied.page_id, self.workspace.page_specs)
        self.assertEqual(closed, [copied.page_id])

    def test_group_copy_registers_auto_title_and_restores_after_rename(self):
        group = self.workspace.create_group("收藏")
        copied = self.workspace.copy_page_to_group("p2", group.group_id)

        self.assertEqual(self.workspace.page_auto_title(copied.page_id), "B 组 副本")
        self.assertFalse(self.workspace.page_title_overridden(copied.page_id))

        self.assertTrue(self.workspace.service.rename_page(copied.page_id, "手动名称").ok)
        self.assertTrue(self.workspace.page_title_overridden(copied.page_id))
        self.panel.restore_name_requested.emit(copied.page_id)

        self.assertEqual(self.workspace.page_by_id(copied.page_id).title, "B 组 副本")
        self.assertFalse(self.workspace.page_title_overridden(copied.page_id))


class PageTreeDragOutTests(_WorkspaceFixture):
    """页面可以拖出树外：载荷带 page_id，外部投放被忽略，树内排序照旧。"""

    def test_drag_payload_carries_the_page_id_and_the_model_data(self):
        mime = self.tree.drag_mime_data(self.item("p2"))

        self.assertIsNotNone(mime)
        self.assertEqual(bytes(mime.data(PAGE_MIME)).decode("utf-8"), "p2")
        self.assertEqual(mime.text(), "p2")
        self.assertTrue(mime.hasFormat("application/x-qabstractitemmodeldatalist"))

    def test_drag_payload_is_empty_without_a_page(self):
        self.assertIsNone(self.tree.drag_mime_data(None))

    def test_external_drop_is_ignored_and_rows_stay(self):
        before = self.panel.visible_page_ids()
        requested = []
        self.panel.reorder_requested.connect(
            lambda *args: requested.append(args)
        )
        mime = QMimeData()
        mime.setData(PAGE_MIME, b"p2")
        event = QDropEvent(
            self.tree.visualItemRect(self.item("p4")).center(),
            Qt.CopyAction,
            mime,
            Qt.LeftButton,
            Qt.NoModifier,
        )

        with patch.object(
            QDropEvent, "source", return_value=self.panel.group_tree
        ):
            self.tree.dropEvent(event)

        self.assertFalse(event.isAccepted())
        self.assertEqual(requested, [])
        self.assertEqual(self.panel.visible_page_ids(), before)
        self.assertIn("p2", self.workspace.page_specs)

    def test_internal_drop_still_reports_a_sibling_reorder(self):
        requested = []
        self.panel.reorder_requested.connect(lambda *args: requested.append(args))
        self.tree._dragged_item = self.item("p1")
        event = QDropEvent(
            self.tree.visualItemRect(self.item("p4")).center(),
            Qt.MoveAction,
            QMimeData(),
            Qt.LeftButton,
            Qt.NoModifier,
        )

        with patch.object(QDropEvent, "source", return_value=self.tree), patch.object(
            self.tree,
            "dropIndicatorPosition",
            return_value=QAbstractItemView.AboveItem,
        ):
            self.tree.dropEvent(event)
        QTest.qWait(20)
        self.tree._dragged_item = None

        self.assertTrue(event.isAccepted())
        self.assertEqual(requested, [("p1", "p4", True)])

    def test_group_page_drag_payload_carries_the_copy_page_id(self):
        group = self.workspace.create_group("拖出分组")
        copied = self.workspace.copy_page_to_group("p2", group.group_id)

        mime = self.panel.group_tree.drag_mime_data(
            self.panel._group_items[copied.page_id]
        )

        self.assertEqual(bytes(mime.data(PAGE_MIME)).decode("utf-8"), copied.page_id)

    def test_drag_ghost_covers_the_dragged_row(self):
        rect = self.tree.visualItemRect(self.item("p2"))

        ghost = self.tree.drag_ghost_pixmap(self.item("p2"))

        self.assertIsNotNone(ghost)
        # 跟随体要盖住被拖的那一行（抓图按设备像素取整，允许略大）。
        self.assertGreaterEqual(ghost.width(), rect.width())
        self.assertGreaterEqual(ghost.height(), rect.height())

    def test_drag_ghost_is_empty_without_an_item(self):
        self.assertIsNone(self.tree.drag_ghost_pixmap(None))

    def test_group_page_drag_ghost_covers_the_row(self):
        group = self.workspace.create_group("拖出分组")
        copied = self.workspace.copy_page_to_group("p2", group.group_id)
        self.panel._group_headers[group.group_id].setExpanded(True)
        QApplication.processEvents()

        ghost = self.panel.group_tree.drag_ghost_pixmap(
            self.panel._group_items[copied.page_id]
        )

        self.assertIsNotNone(ghost)

    def test_group_header_does_not_start_a_page_drag(self):
        group = self.workspace.create_group("仅标题")

        self.assertIsNone(
            self.panel.group_tree.drag_mime_data(
                self.panel._group_headers[group.group_id]
            )
        )


class PageTreeHelperTests(unittest.TestCase):
    """不依赖工作区的纯逻辑。"""

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        theme.apply_siui_palette()

    def test_entry_tooltip_only_shows_the_scope_when_there_is_one(self):
        self.assertEqual(PageTreeEntry("p", "名称").tooltip(), "名称")
        self.assertIn("ROI #1", PageTreeEntry("p", "名称", scope_label="ROI #1").tooltip())

    def test_source_summary_uses_real_metadata_and_can_be_cleared(self):
        panel = PageTreePanel()
        self.addCleanup(panel.deleteLater)
        panel.set_source_summary(
            "WSe₂",
            "WSe2_step.npz",
            (150, 150, 200, 25),
            "NVIDIA GPU",
        )
        self.assertFalse(panel.source_card.isHidden())
        self.assertFalse(panel.source_icon.icon().isNull())
        self.assertEqual(panel.source_icon.sizeHint(), QSize(15, 15))
        self.assertIn("WSe₂", panel.source_name.text())
        self.assertTrue(panel.source_file.text())
        self.assertEqual(panel.source_file.toolTip(), "WSe2_step.npz")
        self.assertEqual(panel.source_meta.text(), "150 × 150 × 200 × 25 · NVIDIA GPU")
        panel.clear_source_summary()
        self.assertTrue(panel.source_card.isHidden())

    def test_source_card_has_no_separate_slider_menu(self):
        panel = PageTreePanel()
        self.addCleanup(panel.deleteLater)
        panel.set_source_summary(
            "合成数据",
            "synthetic.npz",
            (2, 2, 2, 3),
            "CPU",
        )
        self.assertFalse(hasattr(panel, "source_settings_button"))
        self.assertFalse(hasattr(panel, "source_settings_menu"))

    def test_source_card_mouse_release_distinguishes_labels_from_export_button(self):
        panel = PageTreePanel()
        self.addCleanup(panel.deleteLater)
        panel.resize(260, 420)
        panel.set_source_summary(
            "合成数据",
            "synthetic.npz",
            (2, 2, 2, 3),
            "CPU",
        )
        panel.show()
        self.app.processEvents()

        activated = []
        panel.source_assignment_requested.connect(lambda: activated.append("assign"))

        label_pos = panel.source_name.mapTo(panel.source_card, panel.source_name.rect().center())
        QTest.mouseClick(panel.source_card, Qt.LeftButton, Qt.NoModifier, label_pos)
        self.assertEqual(activated, ["assign"])

        activated.clear()
        btn_pos = panel.source_export_button.mapTo(
            panel.source_card, panel.source_export_button.rect().center()
        )
        QApplication.sendEvent(
            panel.source_card,
            QMouseEvent(
                QEvent.MouseButtonRelease,
                btn_pos,
                Qt.LeftButton,
                Qt.NoButton,
                Qt.NoModifier,
            ),
        )
        self.assertEqual(activated, [])

    def test_empty_panel_shows_nothing_and_locates_nothing(self):
        panel = PageTreePanel()
        self.addCleanup(panel.deleteLater)

        self.assertEqual(panel.entry_titles(), [])
        panel.set_current_page("missing")
        panel.reveal_page("missing")
        panel.set_pages({}, {}, None)

        self.assertEqual(panel.visible_page_ids(), [])


if __name__ == "__main__":
    unittest.main()
