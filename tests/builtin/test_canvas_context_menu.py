# -*- coding: utf-8 -*-
"""画布右键菜单（canvas.context_menu）与轴标题编辑入口。"""
from __future__ import annotations

import unittest
from unittest.mock import patch

from PyQt5.QtCore import QEvent, QPointF, Qt
from PyQt5.QtGui import QMouseEvent
from PyQt5.QtWidgets import QAction, QWidget

from bandscope.builtin.canvas.entry import CanvasPlugin
from bandscope.builtin.canvas.service import (
    CANVAS_CONTEXT_MENU_CLOSED_TOPIC,
    CANVAS_CONTEXT_MENU_TOPIC,
    _DEFAULT_THREE_D_AXIS_TITLES,
)
from bandscope.contracts.services import CORE_CANVAS, EXT_UI_SLOTS
from tests.builtin.test_canvas_helpers import (
    ContribPlugin,
    FakePageProvider,
    ensure_app,
    install_harness_extension_owners,
    make_map_snapshot,
    make_page,
    make_volume_snapshot,
)
from tests.support.plugin2_harness import HarnessKernel


class _FakeMenu:
    def __init__(self, parent=None):
        self.parent = parent
        self.actions_list = [object()]
        self.styles = []
        self.exec_positions = []
        self.deleted = 0

    def setStyleSheet(self, qss):
        self.styles.append(qss)

    def actions(self):
        return list(self.actions_list)

    def exec_(self, pos):
        self.exec_positions.append(pos)
        return None

    def deleteLater(self):
        self.deleted += 1


class _FakeShell:
    def __init__(self):
        self.calls = []
        self.menus = []
        self.published = []

    def current_theme(self):
        return "light"

    def build_context_menu(self, slot_id, parent=None):
        self.calls.append((slot_id, parent))
        menu = _FakeMenu(parent)
        self.menus.append(menu)
        return menu

    def show_toast(self, *_args, **_kwargs):
        return None


def _right_click(widget, x=20.0, y=30.0):
    return QMouseEvent(
        QEvent.MouseButtonPress,
        QPointF(float(x), float(y)),
        Qt.RightButton,
        Qt.RightButton,
        Qt.NoModifier,
    )


class CanvasContextMenuTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def setUp(self):
        self.kernel = HarnessKernel()
        install_harness_extension_owners(self.kernel)
        self.shell = _FakeShell()
        self.kernel.activate(
            ContribPlugin(service_id="core.shell", service_impl=self.shell),
            plugin_id="probe.shell",
        )
        self.canvas_instance = self.kernel.activate(CanvasPlugin(), plugin_id="builtin.canvas")
        self.canvas = self.kernel.service(CORE_CANVAS)
        self.addCleanup(self.kernel.shutdown)
        self.requested = []
        self.closed = []
        self.canvas_instance.context.subscribe(
            CANVAS_CONTEXT_MENU_TOPIC, lambda payload: self.requested.append(dict(payload))
        )
        self.canvas_instance.context.subscribe(
            CANVAS_CONTEXT_MENU_CLOSED_TOPIC, lambda payload: self.closed.append(dict(payload))
        )

    def _attach(self, view_id, surface_kind, model, page_id=None, kind=None):
        page_id = page_id or f"p-{view_id}"
        kind = kind or f"probe:ctx{view_id}"
        provider = FakePageProvider(kind, surface_kind=surface_kind, model=model)
        plugin_id = f"probe.pages.{view_id}"
        self.kernel.activate(ContribPlugin(page_types=[provider]), plugin_id=plugin_id)
        page = make_page(page_id, kind, plugin_id)
        self.canvas.attach_view(view_id, page, QWidget())
        return page, self.canvas._views[view_id].surface

    def test_right_click_2d_surface_opens_canvas_context_menu_with_payload(self):
        page, surface = self._attach("v2", "2d", make_map_snapshot())
        viewport = self.canvas.map_2d_data_to_viewport("v2", 0.4, 0.0)
        self.assertIsNotNone(viewport)
        vx, vy = float(viewport[0]), float(viewport[1])
        calls = []
        with patch.object(
            self.canvas,
            "open_context_menu",
            side_effect=lambda vid, gp, vp: calls.append((vid, gp, vp)) or None,
        ):
            event = _right_click(surface.widget(), vx, vy)
            consumed = surface._filter_qt_event(surface.widget(), event)
        self.assertTrue(consumed)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], "v2")
        self.assertEqual(tuple(calls[0][2]), (vx, vy))
        self.assertIsNotNone(calls[0][1])
        # 真实构建路径（不执行阻塞菜单）：事件载荷 + 菜单动作。
        menu = self.canvas.open_context_menu("v2", None, (vx, vy), execute=False)
        try:
            self.assertIsNotNone(menu)
            self.assertEqual(len(self.requested), 1)
            payload = self.requested[0]
            self.assertEqual(payload["view_id"], "v2")
            self.assertEqual(payload["view_kind"], "2d")
            self.assertEqual(payload["page_id"], page.page_id)
            self.assertAlmostEqual(payload["viewport_xy"][0], vx, places=6)
            self.assertAlmostEqual(payload["viewport_xy"][1], vy, places=6)
            expected_data = self.canvas.map_2d_viewport_to_data("v2", vx, vy)
            self.assertIsNotNone(expected_data)
            self.assertAlmostEqual(payload["data_xy"][0], expected_data[0], places=6)
            self.assertAlmostEqual(payload["data_xy"][1], expected_data[1], places=6)
            self.assertTrue(menu.actions())
            self.assertEqual(len(self.closed), 0)
        finally:
            self.canvas.close_context_menu()
        self.assertEqual(len(self.closed), 1)
        self.assertIsNone(self.canvas.context_menu_view_id)

    def test_right_click_3d_surface_opens_canvas_context_menu(self):
        page, surface = self._attach("v3", "3d", make_volume_snapshot())
        calls = []
        with patch.object(
            self.canvas,
            "open_context_menu",
            side_effect=lambda vid, gp, vp: calls.append((vid, gp, vp)) or None,
        ):
            event = _right_click(surface.widget(), 15.0, 25.0)
            consumed = surface._filter_qt_event(surface.widget(), event)
        self.assertTrue(consumed)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], "v3")
        self.assertEqual(tuple(calls[0][2]), (15.0, 25.0))
        menu = self.canvas.open_context_menu("v3", None, (15.0, 25.0), execute=False)
        try:
            self.assertIsNotNone(menu)
            self.assertEqual(len(self.requested), 1)
            payload = self.requested[0]
            self.assertEqual(payload["view_id"], "v3")
            self.assertEqual(payload["view_kind"], "3d")
            self.assertEqual(payload["page_id"], page.page_id)
            self.assertEqual(tuple(payload["viewport_xy"]), (15.0, 25.0))
            self.assertIsNone(payload["data_xy"])
            self.assertTrue(menu.actions())
        finally:
            self.canvas.close_context_menu()
        self.assertEqual(len(self.closed), 1)

    def test_open_context_menu_without_execute_keeps_context_until_closed(self):
        page, _surface = self._attach("v4", "2d", make_map_snapshot())
        menu = self.canvas.open_context_menu("v4", None, (10.0, 12.0), execute=False)
        try:
            self.assertIsNotNone(menu)
            self.assertEqual(len(self.requested), 1)
            self.assertEqual(self.canvas.context_menu_view_id, "v4")
            self.assertEqual(self.canvas.context_menu_context()["page_id"], page.page_id)
            self.assertEqual(len(self.closed), 0)
        finally:
            self.canvas.close_context_menu()
        self.assertIsNone(self.canvas.context_menu_view_id)
        self.assertEqual(self.canvas.context_menu_context(), {})
        self.assertEqual(len(self.closed), 1)

    def test_axis_title_menu_contribution_is_registered(self):
        items = [
            item
            for item in self.canvas_instance.context.contributions(EXT_UI_SLOTS)
            if getattr(item, "item_id", "") == "builtin.canvas:menu_axis_title"
        ]
        self.assertEqual(len(items), 1)
        item = items[0]
        self.assertEqual(item.slot_id, "canvas.context_menu")
        self.assertEqual(item.anchor.relative_to, "anchor:ctx.axis_title")
        self.assertEqual(item.anchor.position, "after")
        self.assertEqual(item.when.view_kinds, ("2d", "3d"))
        self.assertIsNone(getattr(item.action_factory, "__self__", None))
        self.assertIsNone(getattr(item.action_factory, "__closure__", None))
        # 无打开中的右键上下文时工厂返回 None（不污染其他菜单）。
        self.assertIsNone(item.action_factory(self.canvas_instance.context))

    def test_3d_axis_title_edit_and_reset_via_context_menu_factory(self):
        page, _surface = self._attach("v3t", "3d", make_volume_snapshot(), page_id="p-3d-title")
        self.canvas.open_context_menu("v3t", None, (5.0, 5.0), execute=False)
        item = next(
            item
            for item in self.canvas_instance.context.contributions(EXT_UI_SLOTS)
            if getattr(item, "item_id", "") == "builtin.canvas:menu_axis_title"
        )
        menu = item.action_factory(self.canvas_instance.context)
        self.assertIsNotNone(menu)
        self.assertEqual(menu.title(), "轴标题")
        texts = [action.text() for action in menu.actions()]
        self.assertEqual(texts, ["轴标题…", "恢复默认文字"])
        self.assertFalse(menu.actions()[1].isEnabled())
        self.canvas.close_context_menu()

        class _AcceptedDialog:
            Accepted = 1

            def __init__(self, parent, *, axis_names, texts, defaults):
                self.axis_names = tuple(axis_names)
                self.texts = dict(texts)
                self.defaults = tuple(defaults)
                self.deleted = 0

            def exec_(self):
                return self.Accepted

            def restored_default(self):
                return False

            def title_texts(self):
                return {"X": "Kx 自定义", "Y": "", "E": "E 自定义"}

            def deleteLater(self):
                self.deleted += 1

        with patch(
            "bandscope.builtin.canvas.service.ThreeAxisTitlesDialog", _AcceptedDialog
        ):
            changed = self.canvas.edit_three_d_axis_titles(view_id="v3t")
        self.assertTrue(changed)
        resolved = self.canvas.three_d_axis_titles(view_id="v3t")
        self.assertEqual(resolved, {"X": "Kx 自定义", "Y": "", "E": "E 自定义"})
        self.assertEqual(page.page_id, "p-3d-title")
        # 恢复默认文字：清空覆盖。
        self.canvas.open_context_menu("v3t", None, (5.0, 5.0), execute=False)
        menu2 = item.action_factory(self.canvas_instance.context)
        self.assertTrue(menu2.actions()[1].isEnabled())
        menu2.actions()[1].trigger()
        self.assertEqual(
            self.canvas.three_d_axis_titles(view_id="v3t"),
            dict(zip(("X", "Y", "E"), _DEFAULT_THREE_D_AXIS_TITLES)),
        )
        self.assertEqual(self.canvas.three_d_axis_title_overrides(view_id="v3t"), {})
        self.canvas.close_context_menu()
        del texts

    def test_2d_axis_title_context_menu_actions_drive_controller(self):
        _page, surface = self._attach("v2t", "2d", make_map_snapshot(), page_id="p-2d-title")
        self.canvas.open_context_menu("v2t", None, (5.0, 5.0), execute=False)
        item = next(
            item
            for item in self.canvas_instance.context.contributions(EXT_UI_SLOTS)
            if getattr(item, "item_id", "") == "builtin.canvas:menu_axis_title"
        )
        menu = item.action_factory(self.canvas_instance.context)
        self.assertIsNotNone(menu)
        self.assertEqual(
            [action.text() for action in menu.actions()],
            ["横轴标题…", "纵轴标题…", "恢复默认文字", "恢复默认位置"],
        )
        controller = surface.axis_title_controller
        calls = []
        controller.edit = lambda axis: calls.append(axis) or True
        menu.actions()[0].trigger()
        menu.actions()[1].trigger()
        self.assertEqual(calls, ["x", "y"])
        key = controller.context()["key"]
        self.canvas.axis_title_state.set_text(key, "x", "Kx2")
        self.canvas.axis_title_state.set_position(key, "x", (0.2, -0.3))
        self.canvas.open_context_menu("v2t", None, (5.0, 5.0), execute=False)
        menu2 = item.action_factory(self.canvas_instance.context)
        self.assertTrue(menu2.actions()[2].isEnabled())
        self.assertTrue(menu2.actions()[3].isEnabled())
        menu2.actions()[2].trigger()
        menu2.actions()[3].trigger()
        self.assertIsNone(self.canvas.axis_title_state.text(key, "x"))
        self.assertIsNone(self.canvas.axis_title_state.position(key, "x"))
        self.canvas.close_context_menu()


if __name__ == "__main__":
    unittest.main()
