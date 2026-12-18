# -*- coding: utf-8 -*-
"""G4-026：路径工具单击延迟（双击间隔）改名 / 闭合语义回归。"""
from __future__ import annotations

import os
import sys
import unittest
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np

from PyQt5.QtWidgets import QApplication

from bandscope.builtin.slicing.path_tool import PathSliceTool
from bandscope.contracts.canvas import EventAction, PointerEvent2D
from bandscope.core.path_slice import PathNode, draft_nodes

VIEW_ID = "view-path"
PAGE_ID = "page-path"


def ensure_app() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication(sys.argv[:1])
    return app


class _FakeSlicingRuntime:
    def __init__(self, nodes):
        self.params = {"_path_draft": [node.to_mapping() for node in nodes]}
        self.page = SimpleNamespace(
            page_id=PAGE_ID, title="path", provenance={"params": self.params}
        )
        self.x_values = np.array([-1.6, -0.4, 0.4, 1.6], dtype=np.float64)
        self.y_values = np.array([-2.0, 0.0, 2.0], dtype=np.float64)
        self.rename_requests = []
        self.cleared = []
        self.draft_events = []

    def path_context_for_event(self, *, page_id=None, view_id=None):
        return {
            "page": self.page,
            "params": self.params,
            "x_values": self.x_values,
            "y_values": self.y_values,
        }

    def write_path_draft(self, page, nodes):
        self.params["_path_draft"] = [node.to_mapping() for node in nodes]
        return self.page

    def after_draft_changed(self, page, view_id):
        self.draft_events.append(len(draft_nodes(self.params)))

    def request_node_rename(self, page, index, label):
        self.rename_requests.append({"index": int(index), "label": str(label)})

    def clear_preview(self, view_id):
        self.cleared.append(str(view_id))

    def publish_draft_limit(self, page):
        return None

    def _resolve_page(self, page_id):
        return self.page if page_id in (None, PAGE_ID) else None

    def on_path_tool_activated(self, view_id):
        return None

    def on_path_tool_deactivated(self, view_id, reason=""):
        return None


def press_event(physical, *, phase="press", **extra):
    payload = {
        "view_id": VIEW_ID,
        "page_id": PAGE_ID,
        "phase": phase,
        "button": "left",
        "modifiers": frozenset(),
        "viewport_xy": (0.0, 0.0),
        "data_xy": physical,
        "in_axes": True,
        "pixel_tolerance_data": (0.0, 0.0),
    }
    payload.update(extra)
    return PointerEvent2D(**payload)


class PathToolDelayedClickTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def make_tool(self, nodes=None):
        nodes = nodes or [
            PathNode(0.0, 1.0, "P1"),  # 物理 (-1.6, 0.0) 首节点
            PathNode(3.0, 1.0, "P2"),  # 物理 (1.6, 0.0) 非首节点
        ]
        runtime = _FakeSlicingRuntime(nodes)
        tool = PathSliceTool(runtime)
        tool.on_activate(VIEW_ID)
        self.addCleanup(tool.cancel_pending)
        return tool, runtime

    def test_double_click_first_node_after_press_cancels_close_and_renames(self):
        tool, runtime = self.make_tool()
        first = press_event((-1.6, 0.0), phase="press")
        self.assertIs(tool.on_pointer_event(first), EventAction.CONSUME)
        # 1.x：单击首节点只排队延迟闭合，不在双击间隔前立刻追加闭合点。
        self.assertEqual(len(draft_nodes(runtime.params)), 2)
        self.assertIsNotNone(tool._pending_single)
        self.assertEqual(tool._pending_single.get("action"), "close")
        double = press_event((-1.6, 0.0), phase="double_click")
        self.assertIs(tool.on_pointer_event(double), EventAction.CONSUME)
        nodes = draft_nodes(runtime.params)
        self.assertEqual(len(nodes), 2)
        self.assertEqual([node.label for node in nodes], ["P1", "P2"])
        self.assertEqual(runtime.rename_requests, [{"index": 0, "label": "P1"}])
        self.assertIsNone(tool._pending_single)
        # 等待双击间隔结束也不会有副作用
        tool._commit_pending_single()
        self.assertEqual(len(draft_nodes(runtime.params)), 2)
        self.assertEqual(len(runtime.rename_requests), 1)

    def test_press_first_node_waiting_closes_path(self):
        tool, runtime = self.make_tool()
        tool.on_pointer_event(press_event((-1.6, 0.0), phase="press"))
        self.assertEqual(len(draft_nodes(runtime.params)), 2)
        tool._commit_pending_single()  # 模拟双击间隔到期
        nodes = draft_nodes(runtime.params)
        self.assertEqual(len(nodes), 3)
        self.assertAlmostEqual(nodes[-1].x, nodes[0].x)
        self.assertAlmostEqual(nodes[-1].y, nodes[0].y)
        self.assertEqual(runtime.rename_requests, [])
        self.assertIsNone(tool._pending_single)

    def test_press_non_first_node_does_not_rename_or_append(self):
        tool, runtime = self.make_tool()
        self.assertIs(
            tool.on_pointer_event(press_event((1.6, 0.0), phase="press")),
            EventAction.CONSUME,
        )
        self.assertEqual(len(draft_nodes(runtime.params)), 2)
        self.assertEqual(runtime.rename_requests, [])
        self.assertIsNone(tool._pending_single)
        tool._commit_pending_single()
        self.assertEqual(runtime.rename_requests, [])
        self.assertEqual(len(draft_nodes(runtime.params)), 2)

    def test_press_non_first_node_then_double_click_renames_once(self):
        tool, runtime = self.make_tool()
        tool.on_pointer_event(press_event((1.6, 0.0), phase="press"))
        tool.on_pointer_event(press_event((1.6, 0.0), phase="double_click"))
        self.assertEqual(runtime.rename_requests, [{"index": 1, "label": "P2"}])
        tool._commit_pending_single()
        self.assertEqual(len(runtime.rename_requests), 1)

    def test_double_click_blank_does_not_add_node_or_rename(self):
        tool, runtime = self.make_tool()
        tool.on_pointer_event(press_event((-1.6, 0.0), phase="press"))
        result = tool.on_pointer_event(press_event((0.4, 2.0), phase="double_click"))
        self.assertIs(result, EventAction.PASS_THROUGH)
        self.assertEqual(len(draft_nodes(runtime.params)), 2)
        self.assertEqual(runtime.rename_requests, [])

    def test_cancel_and_deactivate_clear_pending_single(self):
        tool, runtime = self.make_tool()
        tool.on_pointer_event(press_event((-1.6, 0.0), phase="press"))
        self.assertIsNotNone(tool._pending_single)
        self.assertIs(
            tool.on_pointer_event(press_event((0.0, 0.0), phase="cancel")),
            EventAction.PASS_THROUGH,
        )
        self.assertIsNone(tool._pending_single)
        tool._commit_pending_single()
        self.assertEqual(len(draft_nodes(runtime.params)), 2)
        tool.on_pointer_event(press_event((-1.6, 0.0), phase="press"))
        tool.on_deactivate(VIEW_ID, "esc")
        self.assertIsNone(tool._pending_single)
        tool._commit_pending_single()
        self.assertEqual(len(draft_nodes(runtime.params)), 2)

    def test_tap_other_point_after_first_node_click_cancels_close_and_adds_point(self):
        tool, runtime = self.make_tool()
        tool.on_pointer_event(press_event((-1.6, 0.0), phase="press"))
        # 新落点取消待定闭合，直接追加新点
        tool.on_pointer_event(press_event((0.4, 2.0), phase="press"))
        nodes = draft_nodes(runtime.params)
        self.assertEqual(len(nodes), 3)
        self.assertIsNone(tool._pending_close)
        self.assertIsNone(tool._pending_single)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
