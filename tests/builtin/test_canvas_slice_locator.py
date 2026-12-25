"""左上角数据体小图控件：绘制、拖拽旋转 / 滚转 / 滚轮与整块标记（不依赖 VTK）。"""
import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
from PyQt5.QtCore import QEvent, QPoint, QPointF, QRectF, Qt
from PyQt5.QtGui import QMouseEvent, QWheelEvent
from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import QApplication, QWidget

from bandscope.core.axis_interval import AxisSpace
from bandscope.core.data_scope import DataScopeDescriptor, ScopedSpatialArray
from bandscope.rendering import slice_locator as locator
from bandscope.builtin.canvas.slice_locator import SliceLocatorWidget


AXIS_KEYS = ("X", "Y", "E")


def make_scene(axis=2, *, low=-0.5, up=0.5, locked=False, flipped=False):
    volume = np.zeros((6, 7, 8), dtype=np.float32)
    _small, frame = locator.prepare_locator_volume(volume, max_axis=4)
    coords = np.linspace(-1.0, 1.0, 8)
    space = AxisSpace(AXIS_KEYS[axis], coords, unit="eV")
    interval = space.as_interval(low=low, up=up, locked=locked)
    projection = locator.parallel_projection(
        locator.camera_spec(frame, flipped=flipped), (148, 148)
    )
    return frame, space, interval, projection


def make_cropped_scene(axis=1, *, low=-0.5, up=0.5, locked=False):
    """裁剪页场景：体只占完整域的一块，轴空间用完整域坐标（标记按全局下标）。"""

    descriptor = DataScopeDescriptor("roi", (10, 12, 14, 1), (2, 7, 3, 9, 4, 11))
    values = np.zeros((6, 7, 8), dtype=np.float32)
    scoped = ScopedSpatialArray(values, descriptor)
    _small, frame = locator.prepare_locator_volume(scoped, max_axis=8)
    coords = np.linspace(-1.0, 1.0, int(frame.full_shape[axis]))
    space = AxisSpace(AXIS_KEYS[axis], coords, unit="eV")
    interval = space.as_interval(low=low, up=up, locked=locked)
    projection = locator.parallel_projection(locator.camera_spec(frame), (148, 148))
    return frame, space, interval, projection


def send_mouse(widget, event_type, position, button, buttons, modifiers=Qt.NoModifier):
    QApplication.sendEvent(widget, QMouseEvent(
        event_type, QPointF(position), button, buttons, modifiers
    ))


def drag(widget, start, target, *, modifiers=Qt.NoModifier):
    """按下 → 移动 → 释放；离屏平台下 QTest.mouseMove 不投递移动事件。"""

    send_mouse(
        widget, QEvent.MouseButtonPress, start, Qt.LeftButton, Qt.LeftButton, modifiers
    )
    middle = QPointF((start.x() + target.x()) / 2.0, (start.y() + target.y()) / 2.0)
    for position in (middle, QPointF(target)):
        send_mouse(
            widget, QEvent.MouseMove, position, Qt.NoButton, Qt.LeftButton, modifiers
        )
    send_mouse(
        widget, QEvent.MouseButtonRelease, QPointF(target), Qt.LeftButton, Qt.NoButton,
        modifiers,
    )
    QApplication.processEvents()


def drag_steps(widget, start, step, count, *, modifiers=Qt.NoModifier):
    """按固定步长连续拖动 count 步（越极点这类连续性用例需要小步长）。"""

    send_mouse(widget, QEvent.MouseButtonPress, start, Qt.LeftButton, Qt.LeftButton, modifiers)
    position = QPointF(start)
    for _ in range(count):
        position = QPointF(position.x() + step[0], position.y() + step[1])
        send_mouse(widget, QEvent.MouseMove, position, Qt.NoButton, Qt.LeftButton, modifiers)
    send_mouse(widget, QEvent.MouseButtonRelease, position, Qt.LeftButton, Qt.NoButton, modifiers)
    QApplication.processEvents()


def click(widget, position, *, modifiers=Qt.NoModifier):
    send_mouse(
        widget, QEvent.MouseButtonPress, position, Qt.LeftButton, Qt.LeftButton, modifiers
    )
    send_mouse(
        widget, QEvent.MouseButtonRelease, position, Qt.LeftButton, Qt.NoButton, modifiers
    )
    QApplication.processEvents()


def send_wheel(widget, delta, position=(74, 74)):
    QApplication.sendEvent(widget, QWheelEvent(
        QPointF(*position), QPointF(*position), QPoint(0, 0), QPoint(0, int(delta)),
        Qt.NoButton, Qt.NoModifier, Qt.NoScrollPhase, False,
    ))
    QApplication.processEvents()


class SliceLocatorWidgetTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def make_widget(self, axis=2, *, flipped=False, **kwargs):
        parent = QWidget()
        parent.resize(600, 400)
        parent.show()
        QApplication.processEvents()
        frame, space, interval, projection = make_scene(axis, flipped=flipped, **kwargs)
        widget = SliceLocatorWidget(parent)
        widget.set_scene(
            axis=axis, space=space, interval=interval, frame=frame, projection=projection
        )
        widget.reposition()
        self.addCleanup(parent.deleteLater)
        return parent, widget, interval

    @staticmethod
    def record(widget):
        events = []
        widget.cameraChanged.connect(lambda: events.append("changed"))
        widget.cameraCommitted.connect(lambda: events.append("committed"))
        return events

    # ------------------------------------------------------------------
    # 场景与绘制
    # ------------------------------------------------------------------
    def test_scene_ready_reports_axis(self):
        _parent, widget, _interval = self.make_widget()
        self.assertTrue(widget.scene_ready)
        self.assertEqual(widget.axis, 2)

    def test_panel_has_no_readout_band(self):
        _parent, widget, _interval = self.make_widget()
        self.assertEqual(widget.height(), widget.IMAGE_SIZE + 2 * widget.PADDING)
        self.assertEqual(widget.width(), widget.IMAGE_SIZE + 2 * widget.PADDING)

    def test_paints_wireframe_and_slab_without_an_image(self):
        _parent, widget, _interval = self.make_widget()
        widget.show()
        QApplication.processEvents()
        pixmap = widget.grab()
        self.assertFalse(pixmap.isNull())
        self.assertGreater(pixmap.width(), 0)
        self.assertGreater(pixmap.height(), 0)

    def test_cropped_scene_draws_the_domain_reference_frame(self):
        parent = QWidget()
        parent.resize(600, 400)
        parent.show()
        QApplication.processEvents()
        frame, space, interval, projection = make_cropped_scene()
        widget = SliceLocatorWidget(parent)
        widget.set_scene(
            axis=1, space=space, interval=interval, frame=frame, projection=projection
        )
        widget.reposition()
        self.addCleanup(parent.deleteLater)
        drawn = []
        original = widget._draw_box_edges

        def spy(painter, corners):
            drawn.append(np.asarray(corners, dtype=np.float64))
            return original(painter, corners)

        widget._draw_box_edges = spy
        widget.grab()
        # 渲染体线框 + 完整域参考框。
        self.assertEqual(len(drawn), 2)
        domain = widget._to_widget(projection.project(frame.domain_corners()))
        np.testing.assert_allclose(drawn[1], domain, atol=1e-9)
        self.assertTrue(np.all(domain >= widget.PADDING - 0.5))
        self.assertTrue(np.all(domain <= widget.PADDING + widget.IMAGE_SIZE + 0.5))

    def test_plain_scene_does_not_draw_a_domain_reference_frame(self):
        _parent, widget, _interval = self.make_widget()
        drawn = []
        original = widget._draw_box_edges

        def spy(painter, corners):
            drawn.append(corners)
            return original(painter, corners)

        widget._draw_box_edges = spy
        widget.grab()
        self.assertEqual(len(drawn), 1)

    def test_cropped_scene_clamps_the_marker_to_the_rendered_box(self):
        parent = QWidget()
        parent.resize(600, 400)
        parent.show()
        QApplication.processEvents()
        frame, space, interval, projection = make_cropped_scene(low=-1.0, up=1.0)
        widget = SliceLocatorWidget(parent)
        widget.set_scene(
            axis=1, space=space, interval=interval, frame=frame, projection=projection
        )
        widget.reposition()
        self.addCleanup(parent.deleteLater)
        low, up = widget._slab_range()
        origin = float(frame.origin_index[1])
        extent = float(frame.extent_index[1])
        expected = tuple(
            min(max(float(value), origin), extent)
            for value in sorted(interval.to_indices(space.coords))
        )
        self.assertEqual((low, up), expected)
        self.assertGreaterEqual(low, origin)
        self.assertLessEqual(up, extent)

    def test_slab_range_follows_the_interval(self):
        _parent, widget, interval = self.make_widget()
        low, up = widget._slab_range()
        expected = interval.to_indices(widget._space.coords)
        self.assertEqual((int(low), int(up)), tuple(sorted(expected)))

    def test_single_layer_slab_has_zero_thickness(self):
        _parent, widget, _interval = self.make_widget(low=0.0, up=0.0, locked=True)
        low, up = widget._slab_range()
        self.assertAlmostEqual(low, up)

    def test_camera_state_reports_direction_up_and_zoom(self):
        _parent, widget, _interval = self.make_widget()
        state = widget.camera_state()
        np.testing.assert_allclose(state["direction"], widget.direction)
        np.testing.assert_allclose(state["view_up"], widget.view_up)
        self.assertEqual(state["zoom"], 1.0)
        self.assertAlmostEqual(widget.azimuth, 45.0, places=6)
        self.assertAlmostEqual(widget.elevation, locator.DEFAULT_ELEVATION, places=6)
        self.assertAlmostEqual(widget.roll, 0.0, places=6)

    def test_far_face_is_drawn_first_from_both_sides(self):
        _parent, widget, _interval = self.make_widget(low=-1.0, up=1.0)
        near_default = widget._ordered_faces()[1]
        _parent, flipped, _interval = self.make_widget(low=-1.0, up=1.0, flipped=True)
        near_flipped = flipped._ordered_faces()[1]
        # 相机绕到对侧后，离相机近的那一端换成了另一面。
        self.assertEqual(len(near_default), 4)
        self.assertEqual(len(near_flipped), 4)
        self.assertFalse(np.allclose(
            np.array([[point.x(), point.y()] for point in near_default]),
            np.array([[point.x(), point.y()] for point in near_flipped]),
        ))

    # ------------------------------------------------------------------
    # 左键拖动：与主 3D 视图同一套轨迹球旋转
    # ------------------------------------------------------------------
    def test_drag_rotates_the_view_and_commits(self):
        _parent, widget, _interval = self.make_widget()
        events = self.record(widget)
        direction, up = widget.direction, widget.view_up
        drag(widget, QPoint(60, 60), QPoint(120, 90))
        self.assertTrue([event for event in events if event == "changed"])
        self.assertEqual(events[-1], "committed")
        size = (widget.IMAGE_SIZE, widget.IMAGE_SIZE)
        for step in ((30, 15), (30, 15)):
            azimuth, elevation = locator.trackball_drag_angles(
                step[0], -step[1], size
            )
            direction, up = locator.trackball_rotate(direction, up, azimuth, elevation)
        np.testing.assert_allclose(widget.direction, direction, atol=1e-9)
        np.testing.assert_allclose(widget.view_up, up, atol=1e-9)

    def test_drag_does_not_touch_the_interval(self):
        _parent, widget, interval = self.make_widget()
        before = (float(interval.low), float(interval.up), float(interval.center))
        drag(widget, QPoint(60, 60), QPoint(140, 100))
        self.assertEqual(
            (float(interval.low), float(interval.up), float(interval.center)), before
        )

    def test_drag_can_flip_over_the_pole(self):
        _parent, widget, _interval = self.make_widget()
        start = widget.direction
        drag_steps(widget, QPoint(74, 20), (0, 1), 133)
        # 竖直拖 133 像素 ≈ 180° 仰角：相机落到正对面，画面全程连续不翻面。
        self.assertLess(float(widget.direction @ start), -0.999)
        self.assertAlmostEqual(float(widget.direction @ widget.view_up), 0.0, places=9)

    def test_up_vector_never_jumps_during_a_pole_crossing(self):
        _parent, widget, _interval = self.make_widget()
        events = []
        previous = widget.view_up
        send_mouse(widget, QEvent.MouseButtonPress, QPointF(74, 20), Qt.LeftButton, Qt.LeftButton)
        position = QPointF(74, 20)
        for _ in range(200):
            position = QPointF(position.x(), position.y() + 1)
            send_mouse(widget, QEvent.MouseMove, position, Qt.NoButton, Qt.LeftButton)
            current = widget.view_up
            events.append(float(current @ previous))
            previous = current
        send_mouse(widget, QEvent.MouseButtonRelease, position, Qt.LeftButton, Qt.NoButton)
        self.assertGreater(min(events), 0.99)

    def test_azimuth_wraps_into_a_signed_range(self):
        _parent, widget, _interval = self.make_widget()
        drag(widget, QPoint(60, 60), QPoint(60 + 800, 60))
        self.assertGreaterEqual(widget.azimuth, -180.0)
        self.assertLess(widget.azimuth, 180.0)

    def test_press_without_scene_does_nothing(self):
        parent = QWidget()
        parent.resize(400, 400)
        widget = SliceLocatorWidget(parent)
        events = self.record(widget)
        drag(widget, QPoint(40, 40), QPoint(90, 90))
        self.assertEqual(events, [])
        self.addCleanup(parent.deleteLater)

    # ------------------------------------------------------------------
    # Ctrl+左键滚转、滚轮推拉；平移手势不提供
    # ------------------------------------------------------------------
    def test_ctrl_drag_rolls_without_turning_the_view(self):
        _parent, widget, _interval = self.make_widget()
        events = self.record(widget)
        direction, up = widget.direction, widget.view_up
        drag(widget, QPoint(120, 40), QPoint(60, 110), modifiers=Qt.ControlModifier)
        self.assertEqual(events[-1], "committed")
        np.testing.assert_allclose(widget.direction, direction, atol=1e-12)
        center = (widget.IMAGE_SIZE / 2.0, widget.IMAGE_SIZE / 2.0)
        expected = up
        for before, after in (((120, 40), (90, 75)), ((90, 75), (60, 110))):
            angle = locator.trackball_roll_angle(
                widget._display_point(QPointF(*before)),
                widget._display_point(QPointF(*after)),
                center,
            )
            _direction, expected = locator.trackball_roll(direction, expected, angle)
        np.testing.assert_allclose(widget.view_up, expected, atol=1e-9)
        self.assertNotAlmostEqual(widget.roll, 0.0, places=3)

    def test_wheel_zooms_in_then_out_and_commits(self):
        _parent, widget, _interval = self.make_widget()
        events = self.record(widget)
        send_wheel(widget, 120)
        self.assertAlmostEqual(widget.zoom, locator.WHEEL_DOLLY_FACTOR, places=12)
        self.assertIn("changed", events)
        self.assertNotIn("committed", events)
        QTest.qWait(widget.WHEEL_COMMIT_MS + 80)
        self.assertEqual(events[-1], "committed")
        send_wheel(widget, -120)
        self.assertAlmostEqual(widget.zoom, 1.0, places=12)

    def test_wheel_needs_a_full_step(self):
        _parent, widget, _interval = self.make_widget()
        send_wheel(widget, 60)
        self.assertEqual(widget.zoom, 1.0)
        send_wheel(widget, 60)
        self.assertAlmostEqual(widget.zoom, locator.WHEEL_DOLLY_FACTOR, places=12)
        # 余量清零：再来半格不会触发第二歩。
        send_wheel(widget, 60)
        self.assertAlmostEqual(widget.zoom, locator.WHEEL_DOLLY_FACTOR, places=12)

    def test_wheel_zoom_is_clamped(self):
        _parent, widget, _interval = self.make_widget()
        for _ in range(30):
            send_wheel(widget, 120)
        self.assertAlmostEqual(widget.zoom, locator.MAX_ZOOM)
        for _ in range(40):
            send_wheel(widget, -120)
        self.assertAlmostEqual(widget.zoom, locator.MIN_ZOOM)

    def test_middle_button_does_not_pan(self):
        _parent, widget, _interval = self.make_widget()
        events = self.record(widget)
        before = (widget.direction, widget.view_up, widget.zoom)
        send_mouse(
            widget, QEvent.MouseButtonPress, QPointF(60, 60), Qt.MiddleButton, Qt.MiddleButton
        )
        send_mouse(
            widget, QEvent.MouseMove, QPointF(120, 100), Qt.NoButton, Qt.MiddleButton
        )
        send_mouse(
            widget, QEvent.MouseButtonRelease, QPointF(120, 100), Qt.MiddleButton, Qt.NoButton
        )
        QApplication.processEvents()
        np.testing.assert_allclose(widget.direction, before[0])
        np.testing.assert_allclose(widget.view_up, before[1])
        self.assertEqual(widget.zoom, before[2])
        self.assertEqual(events, [])

    def test_shift_drag_does_not_pan_or_rotate(self):
        _parent, widget, _interval = self.make_widget()
        events = self.record(widget)
        before = (widget.direction, widget.view_up, widget.zoom)
        drag(widget, QPoint(60, 60), QPoint(120, 100), modifiers=Qt.ShiftModifier)
        np.testing.assert_allclose(widget.direction, before[0])
        np.testing.assert_allclose(widget.view_up, before[1])
        self.assertEqual(widget.zoom, before[2])
        self.assertEqual(events, [])

    # ------------------------------------------------------------------
    # 图像翻转
    # ------------------------------------------------------------------
    def test_apply_flip_turns_the_camera_around_once(self):
        _parent, widget, _interval = self.make_widget()
        direction, up = widget.direction, widget.view_up
        self.assertTrue(widget.apply_flip(True))
        np.testing.assert_allclose(widget.direction, -direction)
        np.testing.assert_allclose(widget.view_up, -up)
        self.assertFalse(widget.apply_flip(True))
        self.assertTrue(widget.apply_flip(False))
        np.testing.assert_allclose(widget.direction, direction)
        np.testing.assert_allclose(widget.view_up, up)

    def test_drag_after_flip_rotates_the_actual_view(self):
        _parent, widget, _interval = self.make_widget()
        widget.apply_flip(True)
        direction, up = widget.direction, widget.view_up
        drag(widget, QPoint(60, 60), QPoint(120, 90))
        size = (widget.IMAGE_SIZE, widget.IMAGE_SIZE)
        for step in ((30, 15), (30, 15)):
            azimuth, elevation = locator.trackball_drag_angles(step[0], -step[1], size)
            direction, up = locator.trackball_rotate(direction, up, azimuth, elevation)
        np.testing.assert_allclose(widget.direction, direction, atol=1e-9)
        np.testing.assert_allclose(widget.view_up, up, atol=1e-9)

    # ------------------------------------------------------------------
    # 折叠与展开
    # ------------------------------------------------------------------
    @staticmethod
    def _collapse_point(widget):
        rect = widget._collapse_button_rect()
        return QPoint(int(rect.center().x()), int(rect.center().y()))

    def test_collapse_button_shrinks_to_the_expand_chip(self):
        _parent, widget, _interval = self.make_widget()
        events = []
        widget.collapsedChanged.connect(events.append)
        camera_events = self.record(widget)
        before = (widget.direction, widget.view_up, widget.zoom)
        click(widget, self._collapse_point(widget))
        self.assertTrue(widget.collapsed)
        self.assertEqual(events, [True])
        self.assertEqual(widget.width(), widget.EXPAND_BUTTON_SIZE)
        self.assertEqual(widget.height(), widget.EXPAND_BUTTON_SIZE)
        self.assertTrue(widget.isVisible())
        # 点折叠图标不会开始拖拽，也不发相机信号。
        np.testing.assert_allclose(widget.direction, before[0])
        np.testing.assert_allclose(widget.view_up, before[1])
        self.assertEqual(widget.zoom, before[2])
        self.assertEqual(camera_events, [])
        pixmap = widget.grab()
        self.assertFalse(pixmap.isNull())
        click(widget, QPoint(widget.width() // 2, widget.height() // 2))
        self.assertFalse(widget.collapsed)
        self.assertEqual(events, [True, False])
        self.assertEqual(widget.width(), widget.IMAGE_SIZE + 2 * widget.PADDING)
        self.assertEqual(widget.height(), widget.IMAGE_SIZE + 2 * widget.PADDING)

    def test_collapse_arrow_points_into_the_corner_and_expand_arrow_points_out(self):
        _parent, widget, _interval = self.make_widget()
        button = widget._collapse_button_rect()
        _tail, collapse_tip, _barbs = widget._corner_glyph_points(button, "top_left")
        self.assertLess(collapse_tip.x(), button.center().x())
        self.assertLess(collapse_tip.y(), button.center().y())
        chip = QRectF(0.0, 0.0, widget.EXPAND_BUTTON_SIZE, widget.EXPAND_BUTTON_SIZE)
        _tail, expand_tip, _barbs = widget._corner_glyph_points(chip, "bottom_right")
        self.assertGreater(expand_tip.x(), chip.center().x())
        self.assertGreater(expand_tip.y(), chip.center().y())

    def test_painted_arrow_direction_matches_the_state(self):
        _parent, widget, _interval = self.make_widget()
        painted = []
        original = widget._paint_corner_glyph

        def spy(painter, rect, *, towards, hovered):
            painted.append(towards)
            return original(painter, rect, towards=towards, hovered=hovered)

        widget._paint_corner_glyph = spy
        widget.grab()
        self.assertEqual(painted, ["top_left"])
        widget.set_collapsed(True)
        widget.grab()
        self.assertEqual(painted, ["top_left", "bottom_right"])

    def test_collapsed_widget_ignores_the_wheel(self):
        _parent, widget, _interval = self.make_widget()
        widget.set_collapsed(True)
        events = self.record(widget)
        send_wheel(widget, 120)
        self.assertEqual(widget.zoom, 1.0)
        self.assertEqual(events, [])
        self.assertTrue(widget.collapsed)

    def test_clear_scene_keeps_the_collapsed_state_of_the_same_page(self):
        _parent, widget, _interval = self.make_widget()
        widget.set_collapsed(True)
        widget.clear_scene()
        # 场景被清掉只是隐藏：同一页重新同步（切到别的视图再切回来）时仍然收起。
        self.assertTrue(widget.collapsed)
        self.assertEqual(widget.width(), widget.EXPAND_BUTTON_SIZE)
        self.assertFalse(widget.isVisible())
        widget.show_collapsed()
        self.assertTrue(widget.isVisible())

    def test_rebinding_the_same_page_keeps_the_collapsed_state(self):
        _parent, widget, _interval = self.make_widget()
        widget.bind_page("page-a")
        widget.set_collapsed(True)
        widget.bind_page("page-a")
        self.assertTrue(widget.collapsed)
        self.assertEqual(widget.page_key, "page-a")

    def test_binding_another_page_restores_the_expanded_state(self):
        _parent, widget, _interval = self.make_widget()
        widget.bind_page("page-a")
        widget.set_collapsed(True)
        widget.bind_page("page-b")
        self.assertFalse(widget.collapsed)
        self.assertEqual(widget.width(), widget.IMAGE_SIZE + 2 * widget.PADDING)
        self.assertEqual(widget.page_key, "page-b")

    def test_unbinding_a_page_restores_the_expanded_state(self):
        _parent, widget, _interval = self.make_widget()
        widget.bind_page("page-a")
        widget.set_collapsed(True)
        widget.bind_page(None)
        self.assertFalse(widget.collapsed)
        self.assertEqual(widget.page_key, "")

    def test_toggle_collapsed_at_switches_only_on_the_buttons(self):
        _parent, widget, _interval = self.make_widget()
        events = []
        widget.collapsedChanged.connect(events.append)
        # 展开时只有右下角的折叠图标算按钮。
        self.assertFalse(widget.toggle_button_at(QPoint(60, 60)))
        self.assertFalse(widget.toggle_collapsed_at(QPoint(60, 60)))
        self.assertFalse(widget.collapsed)
        self.assertTrue(widget.toggle_collapsed_at(self._collapse_point(widget)))
        self.assertTrue(widget.collapsed)
        # 收起后整个控件就是展开按钮。
        self.assertTrue(widget.toggle_collapsed_at(QPoint(3, 3)))
        self.assertFalse(widget.collapsed)
        self.assertEqual(events, [True, False])

    def test_toggle_button_at_is_geometric_even_without_a_scene(self):
        _parent, widget, _interval = self.make_widget()
        widget.clear_scene()
        # 宿主在未聚焦视图上补点：聚焦那一下会先清掉场景，判定只看几何。
        self.assertTrue(widget.toggle_button_at(self._collapse_point(widget)))
        self.assertFalse(widget.toggle_button_at(QPoint(60, 60)))

    def test_press_on_the_buttons_needs_the_scene(self):
        _parent, widget, _interval = self.make_widget()
        events = []
        widget.collapsedChanged.connect(events.append)
        widget.clear_scene()
        click(widget, self._collapse_point(widget))
        self.assertFalse(widget.collapsed)
        widget.set_collapsed(True)
        widget.clear_scene()
        click(widget, QPoint(widget.width() // 2, widget.height() // 2))
        self.assertTrue(widget.collapsed)
        self.assertEqual(events, [True])

    def test_hover_switches_the_cursor_over_the_collapse_button(self):
        _parent, widget, _interval = self.make_widget()
        send_mouse(
            widget, QEvent.MouseMove, QPointF(self._collapse_point(widget)),
            Qt.NoButton, Qt.NoButton,
        )
        self.assertEqual(widget.cursor().shape(), Qt.PointingHandCursor)
        send_mouse(
            widget, QEvent.MouseMove, QPointF(60, 60), Qt.NoButton, Qt.NoButton
        )
        self.assertEqual(widget.cursor().shape(), Qt.OpenHandCursor)

    # ------------------------------------------------------------------
    # 显隐与主题
    # ------------------------------------------------------------------
    def test_clear_scene_hides_the_widget(self):
        _parent, widget, _interval = self.make_widget()
        widget.clear_scene()
        self.assertFalse(widget.scene_ready)
        self.assertFalse(widget.isVisible())

    def test_tiny_canvas_hides_the_widget(self):
        parent, widget, _interval = self.make_widget()
        parent.resize(60, 60)
        widget.reposition()
        self.assertFalse(widget.isVisible())

    def test_theme_refresh_repaints(self):
        _parent, widget, _interval = self.make_widget()
        widget._on_theme_changed("dark")
        self.assertTrue(widget.scene_ready)


if __name__ == "__main__":
    unittest.main()
