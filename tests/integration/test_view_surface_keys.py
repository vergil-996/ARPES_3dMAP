# -*- coding: utf-8 -*-
"""视图网格的渲染面归属：每个视图一个键，一套渲染面只归一个视图。

关闭最后一个视图时宿主把渲染面停靠在自己这边，却没有通知网格；网格里留着指向
同一套渲染面的旧键，新视图接手后旧键还在，按键隐藏时会把活动视图的渲染面藏掉。
"""
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtWidgets import QApplication

from tests.support.view_recipe import control_window, synthetic_npz


class ViewSurfaceOwnershipTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "source.npz"
        synthetic_npz(self.path, seed=3)
        self.window = control_window()
        self.addCleanup(self.window.close)
        self.assertTrue(self.window.load_data(str(self.path)))
        identity = self.window.core.source_identity
        if identity is not None and identity.future is not None:
            identity.future.result(timeout=30)

    def _assert_one_key_per_view(self):
        workspace = self.window.left_workspace
        grid = workspace.view_grid
        self.assertEqual(sorted(grid._surfaces), sorted(grid._order))
        active = workspace.active_view_id
        if active is None:
            return
        surfaces = self.window.view_surfaces(active)
        self.assertIs(grid._surfaces[active], surfaces.stack)
        self.assertFalse(surfaces.stack.isHidden())

    def test_loading_data_leaves_one_surface_key_per_view(self):
        self._assert_one_key_per_view()

    def test_closing_the_last_view_and_reopening_keeps_one_key_per_view(self):
        workspace = self.window.left_workspace
        view_id = workspace.active_view_id
        page_id = workspace.views[view_id].page_id

        workspace.close_view(view_id)
        self.assertIsNone(workspace.active_view_id)
        reopened = workspace.open_view_for_page(page_id)
        self.assertIsNotNone(reopened)

        self._assert_one_key_per_view()


if __name__ == "__main__":
    unittest.main()
