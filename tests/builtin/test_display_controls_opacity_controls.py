import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("MPLBACKEND", "Agg")
from unittest.mock import Mock, patch

import numpy as np
from PyQt5.QtCore import QAbstractAnimation, QEvent, QPoint, QPointF, Qt
from PyQt5.QtGui import QColor, QContextMenuEvent, QMouseEvent
from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import QApplication

from bandscope.ui import theme
from bandscope.ui.opacity_curve_editor import (
    OpacityCurveEditor,
    OpacityInterpolationSwitch,
)
from tests.support.pixels import render_unit_image


def drag_to(widget, position):
    event = QMouseEvent(
        QEvent.MouseMove, QPointF(position), Qt.NoButton, Qt.LeftButton, Qt.NoModifier,
    )
    QApplication.sendEvent(widget, event)


def point_at(intensity, alpha, curve=None):
    curve = curve
    return QPoint(int(round(curve._x(intensity))), int(round(curve._y(alpha))))


class OpacityCurveEditorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def make_editor(self, points=None):
        editor = OpacityCurveEditor()
        editor.resize(320, editor.minimumHeight())
        editor.show()
        self.addCleanup(editor.close)
        self.addCleanup(editor.deleteLater)
        if points is not None:
            editor.set_points(points)
        QApplication.processEvents()
        return editor

    def start_rail(self, editor, intensity):
        curve = editor.curve
        position = QPoint(int(round(curve._x(intensity))), curve._rail_rect().center().y())
        QTest.mousePress(curve, Qt.LeftButton, pos=position)
        return curve, position

    def test_defaults_are_three_smooth_points_on_an_identity_curve(self):
        editor = self.make_editor()
        self.assertEqual(editor.points(), [[0.0, 0.0], [0.5, 0.5], [1.0, 1.0]])
        self.assertEqual(editor.interpolation(), "smooth")
        self.assertAlmostEqual(editor.curve_alpha(0.25), 0.25, places=9)
        self.assertAlmostEqual(editor.curve_alpha(0.75), 0.75, places=9)

    def test_dragging_an_internal_point_adjusts_intensity_and_alpha(self):
        editor = self.make_editor()
        curve = editor.curve
        changed = Mock()
        committed = Mock()
        editor.valueChanged.connect(changed)
        editor.valueCommitted.connect(committed)
        start = point_at(0.5, 0.5, curve)
        end = QPoint(int(round(curve._x(0.7))), int(round(curve._y(0.9))))
        QTest.mousePress(curve, Qt.LeftButton, pos=start)
        drag_to(curve, end)
        self.assertGreater(editor.points()[1][0], 0.65)
        self.assertGreater(editor.points()[1][1], 0.85)
        self.assertGreater(changed.call_count, 0)
        self.assertEqual(committed.call_count, 0)
        QTest.mouseRelease(curve, Qt.LeftButton, pos=end)
        self.assertEqual(committed.call_count, 1)

    def test_curve_points_have_no_outer_or_focus_outline(self):
        original = theme.current_theme()
        self.addCleanup(theme.set_theme, original)
        theme.set_theme("light")
        editor = self.make_editor([[0.0, 0.0], [0.3, 0.4], [1.0, 1.0]])
        curve = editor.curve
        QApplication.processEvents()
        center = curve.point_position(1)
        image = curve.grab().toImage()
        ratio = image.devicePixelRatio() or 1.0
        x, y = int(round(center.x() * ratio)), int(round(center.y() * ratio))
        background = QColor(theme.BG_2)
        self.assertEqual(image.pixelColor(x, y - int(round(8 * ratio))), background)
        point = QPoint(int(round(center.x())), int(round(center.y())))
        QTest.mousePress(curve, Qt.LeftButton, pos=point)
        QTest.mouseRelease(curve, Qt.LeftButton, pos=point)
        curve.setFocus(Qt.MouseFocusReason)
        QApplication.processEvents()
        image = curve.grab().toImage()
        self.assertEqual(image.pixelColor(x, y - int(round(11 * ratio))), background)
        self.assertEqual(image.pixelColor(x, y - int(round(8 * ratio))), background)

    def test_rail_has_no_center_line(self):
        original = theme.current_theme()
        self.addCleanup(theme.set_theme, original)
        editor = self.make_editor()
        curve = editor.curve
        rail = curve._rail_rect()
        for name in ("light", "dark"):
            with self.subTest(theme=name):
                theme.set_theme(name)
                QApplication.processEvents()
                # 1:1 逻辑像素渲染，避免系统缩放把相邻取样行混到同一物理行。
                image = render_unit_image(curve)
                x = int(round(curve._x(0.2)))
                colors = [
                    image.pixelColor(x, logical_y)
                    for logical_y in range(rail.top() + 3, rail.bottom() - 2)
                ]
                self.assertGreater(len({color.rgba() for color in colors}), 1)
                self.assertLess(colors[0].lightness(), colors[-1].lightness())
                for above, below in zip(colors, colors[1:]):
                    channel_step = max(
                        abs(a - b) for a, b in zip(above.getRgb()[:3], below.getRgb()[:3])
                    )
                    self.assertLessEqual(channel_step, 12)

    def test_rail_handle_has_relief_and_keeps_its_dark_center(self):
        editor = self.make_editor()
        curve = editor.curve
        QApplication.processEvents()
        image = curve.grab().toImage()
        ratio = image.devicePixelRatio() or 1.0
        center = curve._rail_point()

        def pixel(dy):
            return image.pixelColor(
                int(round(center.x() * ratio)), int(round((center.y() + dy) * ratio)),
            )

        self.assertEqual(pixel(0), QColor("#111111"))
        self.assertGreater(pixel(-4).lightness(), pixel(0).lightness())
        self.assertLess(pixel(4).lightness(), pixel(0).lightness())

    def test_rail_handle_stays_put_while_dragging_a_curve_point(self):
        editor = self.make_editor([[0.0, 0.0], [0.2, 0.3], [0.6, 0.6], [1.0, 1.0]])
        curve = editor.curve
        before = curve._rail_point()
        start = point_at(0.2, 0.3, curve)
        end = point_at(0.5, 0.8, curve)
        QTest.mousePress(curve, Qt.LeftButton, pos=start)
        drag_to(curve, end)
        QTest.mouseRelease(curve, Qt.LeftButton, pos=end)
        self.assertEqual(curve._rail_point(), before)
        self.assertAlmostEqual(editor.points()[1][0], 0.5, delta=0.03)
        self.assertAlmostEqual(editor.points()[1][1], 0.8, delta=0.03)

    def test_upward_drag_detaches_the_dot_and_backfills_only_after_hitting(self):
        original = theme.current_theme()
        self.addCleanup(theme.set_theme, original)
        theme.set_theme("light")
        editor = self.make_editor()
        curve = editor.curve
        baseline = curve.grab().toImage()
        curve, _rail = self.start_rail(editor, 0.4)
        below = point_at(0.4, 0.15, curve)
        drag_to(curve, below)
        self.assertEqual(curve._mode, "insert")
        self.assertIsNone(curve.backfill_progress())
        dot = curve.moving_dot_position()
        self.assertIsNotNone(dot)
        self.assertAlmostEqual(dot.x(), curve._x(0.4), delta=1.0)
        self.assertAlmostEqual(dot.y(), curve._y(0.15), delta=2.0)
        # 外轮廓仍留在底轨原位，且内部已经空了。
        image = curve.grab().toImage()
        ratio = image.devicePixelRatio() or 1.0
        rail = curve._rail_rect()
        sample = (int(round((curve._x(0.4) + 3) * ratio)),
                  int(round((rail.center().y() - 3) * ratio)))
        self.assertEqual(image.pixelColor(*sample), baseline.pixelColor(*sample))
        # 横向移动不会改变锁定的候选强度，黑点只沿竖直虚线上下走。
        locked_x = dot.x()
        drag_to(curve, QPoint(int(round(curve._x(0.75))), below.y()))
        dot = curve.moving_dot_position()
        self.assertAlmostEqual(dot.x(), locked_x, delta=0.5)
        self.assertAlmostEqual(curve._insert_intensity, 0.4, delta=0.01)
        # 碰到曲线后才生成点，并开始在底轨原位回填。
        above = point_at(0.4, 0.85, curve)
        drag_to(curve, above)
        self.assertEqual(len(editor.points()), 4)
        self.assertEqual(curve._mode, "point")
        self.assertIsNone(curve.moving_dot_position())
        self.assertIsNotNone(curve.backfill_progress())
        QTest.mouseRelease(curve, Qt.LeftButton, pos=above)

    def test_dot_travels_through_the_rail_axis_gap_without_jumping(self):
        editor = self.make_editor([[0.0, 0.0], [0.5, 0.0], [1.0, 1.0]])
        curve = editor.curve
        curve, _rail = self.start_rail(editor, 0.25)
        plot = curve._plot_rect()
        gap_y = plot.bottom() + 12
        gap = QPoint(int(round(curve._x(0.25))), gap_y)
        drag_to(curve, gap)
        dot = curve.moving_dot_position()
        self.assertIsNotNone(dot)
        self.assertAlmostEqual(dot.y(), gap_y, delta=2.0)
        self.assertEqual(len(editor.points()), 3)
        self.assertIsNone(curve.backfill_progress())
        axis = QPoint(int(round(curve._x(0.25))), plot.bottom())
        drag_to(curve, axis)
        self.assertEqual(len(editor.points()), 4)
        self.assertAlmostEqual(editor.points()[1][1], 0.0, delta=0.02)
        QTest.mouseRelease(curve, Qt.LeftButton, pos=axis)

    def test_dragging_back_into_the_rail_reattaches_and_permits_horizontal_drag(self):
        editor = self.make_editor()
        curve = editor.curve
        curve, rail = self.start_rail(editor, 0.3)
        drag_to(curve, point_at(0.3, 0.1, curve))
        self.assertEqual(curve._mode, "insert")
        drag_to(curve, QPoint(int(round(curve._x(0.3))), rail.y()))
        self.assertEqual(curve._mode, "rail")
        self.assertIsNone(curve.moving_dot_position())
        self.assertIsNone(curve.backfill_progress())
        target = QPoint(int(round(curve._x(0.7))), rail.y())
        drag_to(curve, target)
        self.assertAlmostEqual(curve._rail_intensity, 0.7, delta=0.02)
        QTest.mouseRelease(curve, Qt.LeftButton, pos=target)
        self.assertEqual(len(editor.points()), 3)
        curve, rail = self.start_rail(editor, 0.2)
        drag_to(curve, QPoint(int(round(curve._x(0.6))), rail.y()))
        QTest.mouseRelease(curve, Qt.LeftButton, pos=QPoint(int(round(curve._x(0.6))), rail.y()))
        self.assertAlmostEqual(curve._rail_intensity, 0.6, delta=0.02)

    def test_release_before_hitting_restores_the_filled_rail_handle(self):
        original = theme.current_theme()
        self.addCleanup(theme.set_theme, original)
        theme.set_theme("light")
        editor = self.make_editor()
        curve = editor.curve
        curve, rail = self.start_rail(editor, 0.4)
        drag_to(curve, QPoint(int(round(curve._x(0.4))), rail.y() - 14))
        self.assertEqual(curve._mode, "insert")
        QTest.mouseRelease(curve, Qt.LeftButton, pos=QPoint(int(round(curve._x(0.4))), rail.y() - 14))
        self.assertIsNone(curve._mode)
        self.assertIsNone(curve.moving_dot_position())
        self.assertIsNone(curve.backfill_progress())
        self.assertEqual(len(editor.points()), 3)
        image = curve.grab().toImage()
        ratio = image.devicePixelRatio() or 1.0
        rail_rect = curve._rail_rect()
        center = curve._rail_point()
        sample = (int(round(center.x() * ratio)), int(round(rail_rect.center().y() * ratio)))
        self.assertEqual(image.pixelColor(*sample), QColor("#111111"))

    def test_internal_point_stays_between_neighbours_and_endpoints_keep_their_x(self):
        editor = self.make_editor([[0.0, 0.0], [0.3, 0.2], [0.6, 0.6], [1.0, 1.0]])
        curve = editor.curve
        start = point_at(0.3, 0.2, curve)
        far_right = QPoint(int(round(curve._x(0.95))), int(round(curve._y(0.9))))
        QTest.mousePress(curve, Qt.LeftButton, pos=start)
        drag_to(curve, far_right)
        QTest.mouseRelease(curve, Qt.LeftButton, pos=far_right)
        self.assertEqual(editor.points()[1][0], editor.points()[2][0])
        self.assertGreater(editor.points()[1][0], 0.3)

        curve = editor.curve
        start = point_at(0.0, 0.0, curve)
        end = QPoint(int(round(curve._x(0.4))), int(round(curve._y(0.5))))
        QTest.mousePress(curve, Qt.LeftButton, pos=start)
        drag_to(curve, end)
        QTest.mouseRelease(curve, Qt.LeftButton, pos=end)
        self.assertEqual(editor.points()[0][0], 0.0)
        self.assertAlmostEqual(editor.points()[0][1], 0.5, delta=0.02)

        start = point_at(1.0, 1.0, curve)
        end = QPoint(int(round(curve._x(0.2))), int(round(curve._y(0.1))))
        QTest.mousePress(curve, Qt.LeftButton, pos=start)
        drag_to(curve, end)
        QTest.mouseRelease(curve, Qt.LeftButton, pos=end)
        self.assertEqual(editor.points()[-1][0], 1.0)
        self.assertAlmostEqual(editor.points()[-1][1], 0.1, delta=0.02)

    def test_internal_point_dragged_below_zero_keeps_alpha_zero_and_stays(self):
        editor = self.make_editor()
        curve = editor.curve
        start = point_at(0.5, 0.5, curve)
        below = QPoint(int(round(curve._x(0.65))), curve._plot_rect().bottom() + 40)
        QTest.mousePress(curve, Qt.LeftButton, pos=start)
        drag_to(curve, below)
        QTest.mouseRelease(curve, Qt.LeftButton, pos=below)
        points = editor.points()
        self.assertEqual(len(points), 3)
        self.assertEqual(points[1][1], 0.0)
        self.assertAlmostEqual(points[1][0], 0.65, delta=0.02)
        self.assertEqual(editor.selected_index(), 1)

    def test_rail_horizontal_drag_only_repaints(self):
        editor = self.make_editor()
        curve = editor.curve
        changed = Mock()
        committed = Mock()
        editor.valueChanged.connect(changed)
        editor.valueCommitted.connect(committed)
        curve, position = self.start_rail(editor, 0.30)
        end = QPoint(int(round(curve._x(0.62))), position.y())
        drag_to(curve, end)
        QTest.mouseRelease(curve, Qt.LeftButton, pos=end)
        self.assertAlmostEqual(curve._rail_intensity, 0.62, delta=0.02)
        self.assertEqual(editor.points(), [[0.0, 0.0], [0.5, 0.5], [1.0, 1.0]])
        self.assertEqual(changed.call_count, 0)
        self.assertEqual(committed.call_count, 0)

    def test_drag_up_from_rail_inserts_on_the_curve_and_keeps_dragging(self):
        editor = self.make_editor()
        curve = editor.curve
        changed = Mock()
        committed = Mock()
        editor.valueChanged.connect(changed)
        editor.valueCommitted.connect(committed)
        curve, rail = self.start_rail(editor, 0.30)
        on_curve = point_at(0.30, 0.30, curve)
        drag_to(curve, on_curve)
        self.assertEqual(len(editor.points()), 4)
        inserted = editor.selected_index()
        self.assertEqual(inserted, 1)
        self.assertAlmostEqual(editor.points()[1][0], 0.30, delta=0.02)
        self.assertAlmostEqual(editor.points()[1][1], 0.30, delta=0.02)
        self.assertEqual(committed.call_count, 0)

        higher = point_at(0.30, 0.70, curve)
        drag_to(curve, higher)
        self.assertGreater(editor.points()[1][1], 0.65)
        self.assertEqual(len(editor.points()), 4)
        QTest.mouseRelease(curve, Qt.LeftButton, pos=higher)
        self.assertEqual(committed.call_count, 1)
        self.assertGreater(changed.call_count, 0)

    def test_releasing_before_hitting_the_curve_returns_to_the_rail(self):
        editor = self.make_editor()
        curve = editor.curve
        curve, rail = self.start_rail(editor, 0.30)
        slightly_up = QPoint(rail.x(), rail.y() - 14)
        drag_to(curve, slightly_up)
        QTest.mouseRelease(curve, Qt.LeftButton, pos=slightly_up)
        self.assertEqual(len(editor.points()), 3)
        self.assertIsNone(editor.selected_index())

    def test_two_stage_rail_then_up_insert(self):
        editor = self.make_editor()
        curve = editor.curve
        curve, position = self.start_rail(editor, 0.40)
        located = QPoint(int(round(curve._x(0.55))), position.y())
        drag_to(curve, located)
        QTest.mouseRelease(curve, Qt.LeftButton, pos=located)
        self.assertEqual(len(editor.points()), 3)

        press = QPoint(int(round(curve._x(0.55))), curve._rail_rect().center().y())
        QTest.mousePress(curve, Qt.LeftButton, pos=press)
        target = point_at(0.55, 0.62, curve)
        drag_to(curve, target)
        self.assertEqual(len(editor.points()), 4)
        QTest.mouseRelease(curve, Qt.LeftButton, pos=target)
        self.assertAlmostEqual(editor.points()[-1][0], 1.0)

    def test_hitting_an_existing_point_selects_and_drags_it(self):
        editor = self.make_editor()
        curve = editor.curve
        curve, _rail = self.start_rail(editor, 0.50)
        target = point_at(0.50, 0.50, curve)
        drag_to(curve, target)
        self.assertEqual(len(editor.points()), 3)
        self.assertEqual(editor.selected_index(), 1)
        higher = point_at(0.50, 0.8, curve)
        drag_to(curve, higher)
        self.assertGreater(editor.points()[1][1], 0.75)
        QTest.mouseRelease(curve, Qt.LeftButton, pos=higher)

    def test_insert_works_on_a_zero_alpha_curve_segment(self):
        editor = self.make_editor([[0.0, 0.0], [0.5, 0.0], [1.0, 1.0]])
        curve = editor.curve
        curve, _rail = self.start_rail(editor, 0.2)
        target = point_at(0.2, 0.4, curve)
        drag_to(curve, target)
        self.assertEqual(len(editor.points()), 4)
        self.assertAlmostEqual(editor.points()[1][0], 0.2, delta=0.02)
        self.assertAlmostEqual(editor.points()[1][1], 0.0, delta=0.02)
        QTest.mouseRelease(curve, Qt.LeftButton, pos=target)

    def test_delete_key_removes_only_selected_internal_point_and_commits(self):
        editor = self.make_editor([[0.0, 0.0], [0.3, 0.4], [0.6, 0.8], [1.0, 1.0]])
        curve = editor.curve
        committed = Mock()
        editor.valueCommitted.connect(committed)
        curve.setFocus()
        first = point_at(0.0, 0.0, curve)
        QTest.mousePress(curve, Qt.LeftButton, pos=first)
        QTest.mouseRelease(curve, Qt.LeftButton, pos=first)
        self.assertEqual(editor.selected_index(), 0)
        QTest.keyClick(curve, Qt.Key_Delete)
        self.assertEqual(len(editor.points()), 4)

        middle = point_at(0.3, 0.4, curve)
        QTest.mousePress(curve, Qt.LeftButton, pos=middle)
        QTest.mouseRelease(curve, Qt.LeftButton, pos=middle)
        self.assertEqual(editor.selected_index(), 1)
        self.assertEqual(committed.call_count, 0)
        QTest.keyClick(curve, Qt.Key_Delete)
        self.assertEqual(len(editor.points()), 3)
        self.assertEqual(editor.points()[0], [0.0, 0.0])
        self.assertEqual(editor.points()[-1], [1.0, 1.0])
        self.assertEqual(committed.call_count, 1)
        QTest.keyClick(curve, Qt.Key_Delete)
        self.assertEqual(len(editor.points()), 3)

    def test_context_menu_delete_action_removes_the_internal_point(self):
        editor = self.make_editor([[0.0, 0.0], [0.3, 0.4], [0.6, 0.8], [1.0, 1.0]])
        curve = editor.curve
        position = point_at(0.6, 0.8, curve)
        event = QContextMenuEvent(
            QContextMenuEvent.Mouse, position, curve.mapToGlobal(position),
        )
        with patch("bandscope.ui.opacity_curve_editor.QMenu") as menu_class:
            menu = menu_class.return_value
            action = menu.addAction.return_value
            curve.contextMenuEvent(event)
            menu.addAction.assert_called_once_with("删除控制点")
            action.triggered.connect.assert_called_once()
            action.triggered.connect.call_args[0][0]()
        self.assertEqual(len(editor.points()), 3)
        self.assertEqual(editor.points()[1], [0.3, 0.4])

    def test_mode_selector_exposes_only_the_interpolation_switch(self):
        editor = self.make_editor()
        selector = editor.interpolation_selector
        self.assertIsInstance(selector.switch, OpacityInterpolationSwitch)
        self.assertEqual(selector.layout().count(), 1)
        self.assertIs(selector.layout().itemAt(0).widget(), selector.switch)
        self.assertTrue(selector.switch.isVisibleTo(selector))
        self.assertEqual(selector.interpolation(), "smooth")
        self.assertTrue(selector.buttons["smooth"].isChecked())
        self.assertFalse(selector.buttons["linear"].isChecked())
        for button in selector.buttons.values():
            self.assertFalse(button.isVisibleTo(selector))

    def test_mode_switch_keeps_points_and_commits_once_per_roundtrip(self):
        editor = self.make_editor([[0.0, 0.0], [0.3, 0.8], [0.7, 0.2], [1.0, 1.0]])
        before = editor.points()
        changed = Mock()
        committed = Mock()
        editor.valueChanged.connect(changed)
        editor.valueCommitted.connect(committed)
        selector = editor.interpolation_selector
        QTest.mouseClick(selector.switch, Qt.LeftButton)
        self.assertEqual(editor.interpolation(), "linear")
        self.assertTrue(selector.buttons["linear"].isChecked())
        self.assertFalse(selector.buttons["smooth"].isChecked())
        self.assertEqual(editor.points(), before)
        self.assertEqual(changed.call_count, 1)
        self.assertEqual(committed.call_count, 1)
        QTest.mouseClick(selector.switch, Qt.LeftButton)
        self.assertEqual(editor.interpolation(), "smooth")
        self.assertTrue(selector.buttons["smooth"].isChecked())
        self.assertFalse(selector.buttons["linear"].isChecked())
        self.assertEqual(editor.points(), before)
        self.assertEqual(changed.call_count, 2)
        self.assertEqual(committed.call_count, 2)

    def test_legacy_mode_buttons_still_animate_and_commit_once(self):
        editor = self.make_editor()
        selector = editor.interpolation_selector
        changed = Mock()
        committed = Mock()
        editor.valueChanged.connect(changed)
        editor.valueCommitted.connect(committed)
        with patch.object(
            selector.switch, "set_interpolation", wraps=selector.switch.set_interpolation,
        ) as set_interpolation:
            selector.buttons["linear"].click()
            self.assertEqual(editor.interpolation(), "linear")
            self.assertEqual(changed.call_count, 1)
            self.assertEqual(committed.call_count, 1)
            selector.buttons["smooth"].click()
            self.assertEqual(editor.interpolation(), "smooth")
            self.assertEqual(changed.call_count, 2)
            self.assertEqual(committed.call_count, 2)
        self.assertEqual(set_interpolation.call_count, 2)
        set_interpolation.assert_called_with("smooth", animate=True)

    def test_state_restore_stops_animation_without_committing(self):
        editor = self.make_editor()
        selector = editor.interpolation_selector
        changed = Mock()
        committed = Mock()
        editor.valueChanged.connect(changed)
        editor.valueCommitted.connect(committed)
        QTest.mouseClick(selector.switch, Qt.LeftButton)
        self.assertEqual(editor.interpolation(), "linear")
        animations = selector.switch.findChildren(QAbstractAnimation)
        self.assertTrue(any(
            animation.state() == QAbstractAnimation.Running for animation in animations
        ))
        changed.reset_mock()
        committed.reset_mock()

        with patch.object(
            selector.switch, "set_interpolation", wraps=selector.switch.set_interpolation,
        ) as set_interpolation:
            editor.set_opacity({"points": editor.points(), "interpolation": "smooth"})
            set_interpolation.assert_called_once_with("smooth", animate=False)
        self.assertEqual(editor.interpolation(), "smooth")
        self.assertTrue(selector.buttons["smooth"].isChecked())
        self.assertFalse(selector.buttons["linear"].isChecked())
        self.assertEqual(changed.call_count, 0)
        self.assertEqual(committed.call_count, 0)
        self.assertFalse(any(
            animation.state() == QAbstractAnimation.Running for animation in animations
        ))

        with patch.object(
            selector.switch, "set_interpolation", wraps=selector.switch.set_interpolation,
        ) as set_interpolation:
            editor.set_interpolation("linear")
            set_interpolation.assert_called_once_with("linear", animate=False)
        self.assertEqual(editor.interpolation(), "linear")
        self.assertTrue(selector.buttons["linear"].isChecked())
        self.assertFalse(selector.buttons["smooth"].isChecked())
        self.assertEqual(changed.call_count, 0)
        self.assertEqual(committed.call_count, 0)
        self.assertFalse(any(
            animation.state() == QAbstractAnimation.Running
            for animation in selector.switch.findChildren(QAbstractAnimation)
        ))

    def test_mouse_and_keyboard_allow_coincident_points_and_reverse_drag(self):
        editor = self.make_editor([[0.0, 0.0], [0.3, 0.2], [0.6, 0.6], [1.0, 1.0]])
        editor.set_interpolation("linear")
        curve = editor.curve
        QTest.mousePress(curve, Qt.LeftButton, pos=point_at(0.3, 0.2, curve))
        drag_to(curve, point_at(0.95, 0.9, curve))
        QTest.mouseRelease(curve, Qt.LeftButton, pos=point_at(0.95, 0.9, curve))
        self.assertEqual(editor.points()[1][0], 0.6)
        self.assertAlmostEqual(editor.points()[1][1], 0.9, delta=0.02)

        QTest.mousePress(curve, Qt.LeftButton, pos=point_at(0.6, 0.9, curve))
        drag_to(curve, point_at(0.4, 0.7, curve))
        QTest.mouseRelease(curve, Qt.LeftButton, pos=point_at(0.4, 0.7, curve))
        self.assertAlmostEqual(editor.points()[1][0], 0.4, delta=0.02)
        self.assertEqual(editor.points()[2][0], 0.6)

        QTest.mousePress(curve, Qt.LeftButton, pos=point_at(0.4, 0.7, curve))
        QTest.mouseRelease(curve, Qt.LeftButton, pos=point_at(0.4, 0.7, curve))
        for _ in range(400):
            QTest.keyClick(curve, Qt.Key_Right)
        self.assertEqual(editor.points()[1][0], 0.6)
        previous_alpha = editor.points()[1][1]
        QTest.keyClick(curve, Qt.Key_Up)
        self.assertAlmostEqual(editor.points()[1][1], min(1.0, previous_alpha + 0.01))
        self.assertEqual(editor.points()[2][0], 0.6)

    def test_internal_point_can_coincide_with_either_endpoint(self):
        editor = self.make_editor([[0.0, 0.0], [0.4, 0.5], [1.0, 1.0]])
        editor.set_interpolation("linear")
        curve = editor.curve
        QTest.mousePress(curve, Qt.LeftButton, pos=point_at(0.4, 0.5, curve))
        drag_to(curve, point_at(0.0, 0.3, curve))
        QTest.mouseRelease(curve, Qt.LeftButton, pos=point_at(0.0, 0.3, curve))
        self.assertEqual(editor.points()[1][0], 0.0)
        self.assertEqual(editor.points()[0][0], 0.0)
        QTest.mousePress(curve, Qt.LeftButton, pos=point_at(0.0, 0.3, curve))
        drag_to(curve, point_at(1.0, 0.8, curve))
        QTest.mouseRelease(curve, Qt.LeftButton, pos=point_at(1.0, 0.8, curve))
        self.assertEqual(editor.points()[1][0], 1.0)
        self.assertEqual(editor.points()[-1][0], 1.0)

    def test_three_overlapping_points_cycle_and_delete_individually(self):
        editor = self.make_editor([
            [0.0, 0.0], [0.4, 0.5], [0.4, 0.5], [0.4, 0.5], [1.0, 1.0],
        ])
        editor.set_interpolation("linear")
        curve = editor.curve
        position = point_at(0.4, 0.5, curve)
        selected = []
        for _ in range(4):
            QTest.mousePress(curve, Qt.LeftButton, pos=position)
            QTest.mouseRelease(curve, Qt.LeftButton, pos=position)
            selected.append(editor.selected_index())
        self.assertEqual(selected, [1, 2, 3, 1])
        QTest.mousePress(curve, Qt.LeftButton, pos=position)
        QTest.mouseRelease(curve, Qt.LeftButton, pos=position)
        self.assertEqual(editor.selected_index(), 2)
        self.assertTrue(editor.delete_selected_point())
        self.assertEqual(len(editor.points()), 4)
        self.assertEqual(sum(point[0] == 0.4 for point in editor.points()), 2)

    def test_rail_can_insert_a_point_inside_an_existing_hit_radius(self):
        editor = self.make_editor([[0.0, 0.0], [0.3, 0.4], [1.0, 1.0]])
        editor.set_interpolation("linear")
        curve, _rail = self.start_rail(editor, 0.303)
        intensity = curve._rail_intensity
        target = point_at(intensity, curve.curve_alpha(intensity), curve)
        drag_to(curve, target)
        self.assertEqual(len(editor.points()), 4)
        inserted = editor.points()[editor.selected_index()][0]
        self.assertNotEqual(inserted, 0.3)
        self.assertLess(abs(inserted - 0.3), 0.01)
        QTest.mouseRelease(curve, Qt.LeftButton, pos=target)

    def test_smooth_insert_commit_mode_switch_and_reopen_preserve_shape(self):
        editor = self.make_editor([[0.0, 0.0], [0.25, 0.8], [0.6, 0.2], [1.0, 0.9]])
        curve = editor.curve
        samples = np.linspace(0.0, 1.0, 501)
        before = np.array([curve.curve_alpha(value) for value in samples])
        committed = Mock()
        editor.valueCommitted.connect(committed)
        curve, _rail = self.start_rail(editor, 0.4)
        intensity = curve._rail_intensity
        target = point_at(intensity, curve.curve_alpha(intensity), curve)
        drag_to(curve, target)
        self.assertEqual(len(editor.points()), 5)
        self.assertEqual(committed.call_count, 0)
        QTest.mouseRelease(curve, Qt.LeftButton, pos=target)
        self.assertEqual(committed.call_count, 1)
        after = np.array([curve.curve_alpha(value) for value in samples])
        np.testing.assert_allclose(after, before, atol=1.0e-12, rtol=0.0)

        editor.interpolation_selector.buttons["linear"].click()
        editor.interpolation_selector.buttons["smooth"].click()
        restored = np.array([curve.curve_alpha(value) for value in samples])
        np.testing.assert_allclose(restored, before, atol=1.0e-12, rtol=0.0)

        other = self.make_editor()
        other.set_opacity(editor.opacity())
        reopened = np.array([other.curve_alpha(value) for value in samples])
        np.testing.assert_allclose(reopened, before, atol=1.0e-12, rtol=0.0)

    def test_backfill_animation_runs_without_emitting_render_signals(self):
        editor = self.make_editor()
        curve = editor.curve
        changed = Mock()
        committed = Mock()
        editor.valueChanged.connect(changed)
        editor.valueCommitted.connect(committed)
        curve._start_backfill(0.4)
        self.assertIsNotNone(curve.backfill_progress())
        QApplication.processEvents()
        self.assertEqual(changed.call_count, 0)
        self.assertEqual(committed.call_count, 0)
        curve._backfill_timer.stop()
        curve._backfill_start = None

    def test_deleted_editor_does_not_receive_later_theme_changes(self):
        from bandscope.ui import theme

        original = theme.current_theme()
        self.addCleanup(theme.set_theme, original)
        editor = OpacityCurveEditor()
        editor.deleteLater()
        QApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        theme.set_theme("dark" if original == "light" else "light")
        theme.set_theme(original)

    def test_curve_renders_in_narrow_panel_and_tracks_theme(self):
        from bandscope.ui import theme

        original = theme.current_theme()
        self.addCleanup(theme.set_theme, original)
        editor = self.make_editor([[0.0, 0.0], [0.4, 0.6], [1.0, 1.0]])
        editor.resize(200, editor.minimumHeight())
        QApplication.processEvents()
        for name in ("light", "dark"):
            theme.set_theme(name)
            QApplication.processEvents()
            image = editor.grab()
            self.assertFalse(image.isNull())
            self.assertGreater(image.width(), 100)


if __name__ == "__main__":
    unittest.main()
