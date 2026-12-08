# -*- coding: utf-8 -*-
"""每视图渲染面的接手：新建、停靠与复用池里的旧画布都要重新取景。

新画布的相机停在 VTK 默认位置（落在数据体包围盒内部），不重新取景的话数据体
整个在视野外；宿主在第一次三维渲染时消费 ``pending_default_camera``。
"""
import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtWidgets import QApplication

from bandscope.app.view_surfaces import ViewSurfaces
from bandscope.app.view_surfaces_host import ViewSurfacesMixin
from bandscope.ui import theme


class _NullVolumeSession:
    def clear(self, *, render=False):
        pass


def _surfaces(view_id):
    return ViewSurfaces(
        view_id=view_id,
        stack=None,
        plotter=None,
        fig=None,
        canvas_2d=None,
        ax_2d=None,
        blank=None,
        volume_session=_NullVolumeSession(),
    )


class _Host(ViewSurfacesMixin):
    def __init__(self):
        self._init_view_surfaces_state()
        self.created = []

    def _create_view_surfaces(self, view_id=None):
        surfaces = _surfaces(view_id)
        self.created.append(surfaces)
        self.__dict__["_view_surfaces"][view_id] = surfaces
        return surfaces


class ViewSurfacesTakeoverTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        theme.apply_siui_palette()

    def setUp(self):
        self.host = _Host()

    def test_new_surfaces_need_a_default_camera(self):
        surfaces = self.host._surfaces_for_view("a")

        self.assertTrue(surfaces.pending_default_camera)

    def test_surfaces_taken_from_the_pool_need_a_default_camera(self):
        first = self.host._surfaces_for_view("a")
        first.pending_default_camera = False
        registry = self.host.__dict__["_view_surfaces"]
        registry.pop("a")
        self.host.__dict__["_surface_pool"].append(first)

        second = self.host._surfaces_for_view("b")

        self.assertIs(second, first)
        self.assertEqual(second.view_id, "b")
        self.assertTrue(second.pending_default_camera)
        self.assertEqual(self.host.created, [first])

    def test_parked_surfaces_need_a_default_camera(self):
        first = self.host._surfaces_for_view("a")
        first.pending_default_camera = False
        registry = self.host.__dict__["_view_surfaces"]
        registry.pop("a")
        registry[None] = first

        second = self.host._surfaces_for_view("b")

        self.assertIs(second, first)
        self.assertTrue(second.pending_default_camera)
        self.assertNotIn(None, registry)
        self.assertIs(registry["b"], first)

    def test_surfaces_already_bound_to_the_view_keep_their_camera(self):
        first = self.host._surfaces_for_view("a")
        first.pending_default_camera = False

        again = self.host._surfaces_for_view("a")

        self.assertIs(again, first)
        self.assertFalse(again.pending_default_camera)


if __name__ == "__main__":
    unittest.main()
