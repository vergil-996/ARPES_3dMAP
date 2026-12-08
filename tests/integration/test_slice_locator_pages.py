"""切片定位器在真实建页链路上的显隐、标记跟随与旋转/翻转。"""
import copy
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
from PyQt5.QtCore import QEvent, QPoint, QPointF, Qt
from PyQt5.QtGui import QMouseEvent, QWheelEvent
from PyQt5.QtWidgets import QApplication

from bandscope.rendering.refresh_pipeline import RefreshCause, RenderQuality
from bandscope.rendering.slice_locator import WHEEL_DOLLY_FACTOR
from bandscope.ui.result_workspace import AnalysisPageSpec
from tests.support.view_recipe import control_window, synthetic_npz


class SliceLocatorPageTests(unittest.TestCase):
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
        self.source = self.window.left_workspace.current_spec()

    # ------------------------------------------------------------------
    # 辅助
    # ------------------------------------------------------------------
    def _render(self, quality=RenderQuality.EXACT):
        self.window._render_active_page(quality, RefreshCause.PAGE_ACTIVATION)

    def _build_slice(self, axis):
        spec = self.window._build_canvas_axis_slice_spec(self.source, axis)
        self.assertIsNotNone(spec)
        self.window.left_workspace.add_page(spec)
        self._render()
        return spec

    def _build_home_slice(self, axis=2, index=3):
        params = copy.deepcopy(self.source.params)
        spec = AnalysisPageSpec(
            self.window._make_page_id(),
            "单层切片",
            "home",
            "system",
            params=params,
            source_page_id=self.source.page_id,
            source_title=self.source.title,
            data_scope_id=self.source.data_scope_id,
        )
        self.window._seed_control_state_for_spec(spec)
        self.window._seed_axis_interval_params(
            spec, axis_index=axis, low=index, up=index, mid=index, locked=True
        )
        spec.params["home_slice_info"] = {
            "axis": int(axis), "index": int(index), "mode": "integral",
            "range": (int(index), int(index)),
        }
        self.window.left_workspace.add_page(spec)
        self._render()
        return spec

    @staticmethod
    def _drag(locator, start, target, *, modifiers=Qt.NoModifier):
        """按下 → 移动 → 释放；离屏平台下 QTest.mouseMove 不投递移动事件。"""

        QApplication.sendEvent(locator, QMouseEvent(
            QEvent.MouseButtonPress, QPointF(start), Qt.LeftButton, Qt.LeftButton,
            modifiers,
        ))
        middle = QPointF((start.x() + target.x()) / 2.0, (start.y() + target.y()) / 2.0)
        for position in (middle, QPointF(target)):
            QApplication.sendEvent(locator, QMouseEvent(
                QEvent.MouseMove, position, Qt.NoButton, Qt.LeftButton, modifiers,
            ))
        QApplication.sendEvent(locator, QMouseEvent(
            QEvent.MouseButtonRelease, QPointF(target), Qt.LeftButton, Qt.NoButton,
            modifiers,
        ))
        QApplication.processEvents()

    @staticmethod
    def _click(locator, position):
        QApplication.sendEvent(locator, QMouseEvent(
            QEvent.MouseButtonPress, QPointF(position), Qt.LeftButton, Qt.LeftButton,
            Qt.NoModifier,
        ))
        QApplication.sendEvent(locator, QMouseEvent(
            QEvent.MouseButtonRelease, QPointF(position), Qt.LeftButton, Qt.NoButton,
            Qt.NoModifier,
        ))
        QApplication.processEvents()

    @staticmethod
    def _collapse_point(locator):
        rect = locator._collapse_button_rect()
        return QPoint(int(rect.center().x()), int(rect.center().y()))

    @staticmethod
    def _wheel(locator, delta):
        position = QPointF(74, 74)
        QApplication.sendEvent(locator, QWheelEvent(
            position, position, QPoint(0, 0), QPoint(0, int(delta)),
            Qt.NoButton, Qt.NoModifier, Qt.NoScrollPhase, False,
        ))
        QApplication.processEvents()

    # ------------------------------------------------------------------
    # 用例
    # ------------------------------------------------------------------
    def test_axis_integral_pages_show_the_locator(self):
        for axis in (0, 1, 2):
            with self.subTest(axis=axis):
                self.window.left_workspace.activate_page(self.source.page_id)
                spec = self._build_slice(axis)
                locator = self.window.slice_locator
                self.assertTrue(locator.scene_ready)
                self.assertEqual(locator.axis, axis)
                low, up = locator._slab_range()
                expected = sorted(
                    (int(spec.params["low"]), int(spec.params["up"]))
                )
                self.assertEqual((int(low), int(up)), tuple(expected))

    def test_dragging_rotates_the_view_without_touching_the_range(self):
        spec = self._build_slice(2)
        locator = self.window.slice_locator
        interval = self.window.axis_interval
        before_interval = (float(interval.low), float(interval.up), float(interval.center))
        before_indices = (int(spec.params["low"]), int(spec.params["up"]))
        before_direction = locator.direction
        self._drag(locator, QPoint(60, 60), QPoint(130, 95))
        self.assertFalse(np.allclose(locator.direction, before_direction))
        self.assertEqual(
            (float(interval.low), float(interval.up), float(interval.center)),
            before_interval,
        )
        self.assertEqual(
            (int(spec.params["low"]), int(spec.params["up"])), before_indices
        )

    def test_marker_follows_the_footer_interval(self):
        self._build_slice(2)
        locator = self.window.slice_locator
        interval = self.window.axis_interval
        before = locator._slab_range()
        interval.set_low(float(interval.minimum))
        self.window._refresh_slice_locator_marker()
        after = locator._slab_range()
        self.assertNotEqual(before, after)
        self.assertAlmostEqual(after[0], float(locator._frame.origin_index[2]))

    def test_home_single_layer_slice_shows_a_zero_thickness_slab(self):
        spec = self._build_home_slice(axis=2, index=3)
        locator = self.window.slice_locator
        self.assertTrue(locator.scene_ready)
        self.assertEqual(locator.axis, 2)
        low, up = locator._slab_range()
        self.assertAlmostEqual(low, up)
        info = spec.params.get("home_slice_info") or {}
        self.assertEqual(int(info.get("axis", -1)), 2)

    def test_e_flip_switch_changes_the_locator_camera(self):
        self._build_slice(2)
        locator = self.window.slice_locator
        frame = locator._frame
        self.assertFalse(self.window._locator_flip_desired())
        plain = self.window._locator_camera(frame)
        self.window.timeline_bar.switch_flip.setChecked(True)
        self.assertTrue(self.window._locator_flip_desired())
        flipped = self.window._locator_camera(frame)
        np.testing.assert_allclose(
            flipped["position"] - flipped["focal_point"],
            -(plain["position"] - plain["focal_point"]),
        )
        np.testing.assert_allclose(flipped["view_up"], -plain["view_up"])
        # 开关保持不变时再读一次不会重复翻转。
        again = self.window._locator_camera(frame)
        np.testing.assert_allclose(again["position"], flipped["position"])
        self.window.timeline_bar.switch_flip.setChecked(False)
        restored = self.window._locator_camera(frame)
        np.testing.assert_allclose(restored["position"], plain["position"])
        np.testing.assert_allclose(restored["view_up"], plain["view_up"])

    def test_ctrl_drag_rolls_and_wheel_zooms_without_touching_the_range(self):
        spec = self._build_slice(2)
        locator = self.window.slice_locator
        interval = self.window.axis_interval
        before_interval = (float(interval.low), float(interval.up), float(interval.center))
        before_indices = (int(spec.params["low"]), int(spec.params["up"]))
        before_direction = locator.direction
        before_roll = locator.roll
        self._drag(locator, QPoint(120, 40), QPoint(60, 110), modifiers=Qt.ControlModifier)
        np.testing.assert_allclose(locator.direction, before_direction, atol=1e-12)
        self.assertNotAlmostEqual(locator.roll, before_roll, places=3)

        frame = locator._frame
        plain = self.window._locator_camera(frame)
        self._wheel(locator, 120)
        self.assertAlmostEqual(locator.zoom, WHEEL_DOLLY_FACTOR, places=12)
        closer = self.window._locator_camera(frame)
        self.assertAlmostEqual(
            plain["parallel_scale"] / closer["parallel_scale"], WHEEL_DOLLY_FACTOR,
            places=9,
        )
        np.testing.assert_allclose(closer["position"], plain["position"])
        self.assertEqual(
            (float(interval.low), float(interval.up), float(interval.center)),
            before_interval,
        )
        self.assertEqual(
            (int(spec.params["low"]), int(spec.params["up"])), before_indices
        )

    def test_collapse_keeps_only_the_expand_chip_and_expand_renders_again(self):
        spec = self._build_slice(2)
        locator = self.window.slice_locator
        self.assertTrue(locator.scene_ready)
        self._click(locator, self._collapse_point(locator))
        self.assertTrue(locator.collapsed)
        # 测试窗口没有 show()：用 isHidden 判断控件自己有没有被收起。
        self.assertFalse(locator.isHidden())
        self.assertEqual(locator.width(), locator.EXPAND_BUTTON_SIZE)
        # 收起期间宿主不取数、不渲染：清掉缓存后重新同步不会重建。
        self.window._slice_locator_cache = None
        self.window._slice_locator_volume_cache = None
        self.window._sync_slice_locator(spec, self.window.current_render_context)
        self.assertIsNone(self.window.__dict__.get("_slice_locator_cache"))
        self.assertIsNone(self.window.__dict__.get("_slice_locator_volume_cache"))
        self.assertTrue(locator.collapsed)
        # 点展开按钮：宿主补一次渲染。
        self._click(locator, QPoint(locator.width() // 2, locator.height() // 2))
        self.assertFalse(locator.collapsed)
        self.assertTrue(locator.scene_ready)
        self.assertIsNotNone(self.window.__dict__.get("_slice_locator_volume_cache"))
        self.assertEqual(locator.width(), locator.IMAGE_SIZE + 2 * locator.PADDING)

    def test_flip_while_collapsed_applies_on_expand(self):
        self._build_slice(2)
        locator = self.window.slice_locator
        before_direction = locator.direction
        before_up = locator.view_up
        self._click(locator, self._collapse_point(locator))
        self.assertTrue(locator.collapsed)
        # 收起期间宿主不更新相机：翻转开关先记着，展开时补上。
        self.window.timeline_bar.switch_flip.setChecked(True)
        self.assertTrue(self.window._locator_flip_desired())
        np.testing.assert_allclose(locator.direction, before_direction)
        self._click(locator, QPoint(locator.width() // 2, locator.height() // 2))
        self.assertFalse(locator.collapsed)
        np.testing.assert_allclose(locator.direction, -before_direction)
        np.testing.assert_allclose(locator.view_up, -before_up)
        self.window.timeline_bar.switch_flip.setChecked(False)
        self.window._resync_slice_locator()
        np.testing.assert_allclose(locator.direction, before_direction)
        np.testing.assert_allclose(locator.view_up, before_up)

    def test_collapse_does_not_survive_a_page_switch(self):
        self._build_slice(2)
        locator = self.window.slice_locator
        self._click(locator, self._collapse_point(locator))
        self.assertTrue(locator.collapsed)
        self.window.left_workspace.activate_page(self.source.page_id)
        with patch.object(self.window.volume_session, "render", lambda *args, **kwargs: None):
            self._render()
        self.assertFalse(locator.collapsed)
        self._build_slice(1)
        self.assertFalse(locator.collapsed)
        self.assertTrue(locator.scene_ready)
        self.assertEqual(locator.axis, 1)

    def test_three_dimensional_home_page_hides_the_locator(self):
        self._build_slice(2)
        self.assertTrue(self.window.slice_locator.scene_ready)
        self.window.left_workspace.activate_page(self.source.page_id)
        context = self.window._compute_render_context(self.source)
        self.assertEqual(context.get("view"), "3d")
        # 测试替身没有 VTK 体渲染：只跑宿主分支，验证 3D 页会收起定位器。
        with patch.object(self.window.volume_session, "render", lambda *args, **kwargs: None):
            self._render()
        self.assertFalse(self.window.slice_locator.scene_ready)
        self.assertFalse(self.window.slice_locator.isVisible())

    def test_non_2d_context_hides_the_locator(self):
        spec = self._build_slice(2)
        self.assertTrue(self.window.slice_locator.scene_ready)
        self.window._sync_slice_locator(spec, {"view": "3d"})
        self.assertFalse(self.window.slice_locator.scene_ready)

    def test_rotation_changes_the_cached_data_signature(self):
        spec = self._build_slice(2)
        first = self.window._locator_volume_for_spec(spec, exact=True)
        self.assertIsNotNone(first)
        self.window.rotation_angle = 30.0
        second = self.window._locator_volume_for_spec(spec, exact=True)
        self.assertIsNotNone(second)
        self.assertNotEqual(first[2], second[2])

    def test_page_close_forgets_the_cached_image(self):
        spec = self._build_slice(2)
        self.window._slice_locator_cache = {
            "key": None, "image": None, "projection": None, "frame": None,
            "page_id": str(spec.page_id),
        }
        self.window._forget_slice_locator_page(spec.page_id)
        self.assertIsNone(self.window._slice_locator_cache)


if __name__ == "__main__":
    unittest.main()
