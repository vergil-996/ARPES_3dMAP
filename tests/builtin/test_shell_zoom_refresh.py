# -*- coding: utf-8 -*-
"""工作区仅缩放 / 几何变化事件必须驱动外壳槽位与悬浮工具栏刷新。"""
from __future__ import annotations

import os
import sys
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtWidgets import QApplication, QLabel

from bandscope.builtin.shell.service import WORKSPACE_EVENT_TOPICS
from bandscope.builtin.shell.topics import (
    EVENT_WORKSPACE_VIEW_GEOMETRY_CHANGED,
    EVENT_WORKSPACE_VIEW_ZOOM_CHANGED,
)
from bandscope.contracts.plugin import BandScopePlugin
from bandscope.contracts.services import CORE_SHELL, EXT_UI_SLOTS
from bandscope.contracts.ui import SlotContribution
from tests.builtin.test_shell_slots import _shell_plugin, make_harness_kernel


class _Recorder:
    def __init__(self):
        self.contexts = []

    def matches(self, context):
        self.contexts.append(context)
        return True


class _PublisherPlugin(BandScopePlugin):
    def __init__(self, contribution):
        self.contribution = contribution
        self.ctx = None

    def activate(self, ctx):
        self.ctx = ctx
        ctx.contribute(EXT_UI_SLOTS, self.contribution)


class ShellZoomSlotRefreshTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication(sys.argv[:1])

    def setUp(self):
        self.kernel = make_harness_kernel()
        self.addCleanup(self.kernel.shutdown)
        self.kernel.activate(_shell_plugin(), plugin_id="builtin.shell", version="2.0.0")
        self.shell = self.kernel.service(CORE_SHELL)
        self.window = self.shell._ensure_window_raw()
        self.window.show()
        self.app.processEvents()
        self.recorder = _Recorder()
        self.publisher = _PublisherPlugin(
            SlotContribution(
                item_id="probe:zoom.refresh",
                slot_id="top_toolbar.left",
                when=self.recorder,
                widget_factory=lambda parent, ctx: QLabel("zoom-probe", parent),
            )
        )
        self.kernel.activate(
            self.publisher, plugin_id="probe.zoom", version="1.0.0"
        )
        self.shell.refresh_slots()
        self.app.processEvents()

    def tearDown(self):
        try:
            self.kernel.shutdown()
        except Exception:
            pass
        app = QApplication.instance()
        if app is not None:
            app.processEvents()

    def test_zoom_and_geometry_topics_are_subscribed(self):
        self.assertIn(EVENT_WORKSPACE_VIEW_ZOOM_CHANGED, WORKSPACE_EVENT_TOPICS)
        self.assertIn(EVENT_WORKSPACE_VIEW_GEOMETRY_CHANGED, WORKSPACE_EVENT_TOPICS)

    def test_zoom_only_change_refreshes_toolbar_slots(self):
        self.recorder.contexts.clear()
        self.publisher.ctx.publish(
            EVENT_WORKSPACE_VIEW_ZOOM_CHANGED,
            {"view_id": "v1", "zoomed": True, "view_count": 2},
        )
        self.app.processEvents()
        self.assertTrue(
            self.recorder.contexts,
            "workspace.view_zoom_changed 未触发外壳槽位/工具栏刷新",
        )

    def test_geometry_only_change_refreshes_toolbar_slots(self):
        self.recorder.contexts.clear()
        self.publisher.ctx.publish(
            EVENT_WORKSPACE_VIEW_GEOMETRY_CHANGED,
            {"view_count": 2},
        )
        self.app.processEvents()
        self.assertTrue(
            self.recorder.contexts,
            "workspace.view_geometry_changed 未触发外壳槽位/工具栏刷新",
        )


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
