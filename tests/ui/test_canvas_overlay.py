import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtCore import QEvent, QPoint, QRect, Qt, QTimer
from PyQt5.QtGui import QColor, QImage, QMouseEvent
from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import (
    QApplication,
    QDialog,
    QFrame,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from bandscope.app.qt_bootstrap import configure_qt_plugin_path

configure_qt_plugin_path()

from bandscope.ui import theme
from bandscope.ui.canvas_overlay import CanvasToolOverlay


def view_point(parent, widget):
    """浮窗左上角在所属视图坐标系里的位置。"""
    return parent.mapFromGlobal(widget.mapToGlobal(QPoint(0, 0)))


def view_rect(parent, widget):
    """浮窗在所属视图坐标系里的矩形。

    工具条与次级栏现在是顶层透明浮窗，自身坐标是全局的；断言仍按「相对所属视图」
    来写，才能继续验证夹紧、不出视图这些契约。
    """
    return QRect(view_point(parent, widget), widget.size())


class CanvasToolOverlayTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def make_overlay(self):
        parent = QWidget()
        parent.resize(800, 600)
        overlay = CanvasToolOverlay(parent)
        self.addCleanup(parent.deleteLater)
        buttons = [overlay.crop_button, overlay.export_button]
        return parent, overlay, buttons

    def test_existing_actions_move_into_the_canvas_tool_group(self):
        parent, overlay, buttons = self.make_overlay()
        crop_button, export_button = buttons
        self.assertIs(export_button.parentWidget(), overlay)
        self.assertIs(overlay.selection_button.parentWidget(), overlay)
        self.assertIs(overlay.selection_panel.parentWidget(), parent)
        self.assertIsInstance(overlay.selection_panel, QFrame)
        self.assertIsInstance(overlay.selection_panel.layout(), QVBoxLayout)
        # Qt.Tool 的标志位里含 Popup 位（Qt::Tool = Popup | Dialog），所以按窗口类型判断。
        self.assertEqual(overlay.selection_panel.windowType(), Qt.Tool)
        self.assertTrue(overlay.selection_panel.testAttribute(Qt.WA_TranslucentBackground))
        self.assertTrue(overlay.selection_panel.testAttribute(Qt.WA_ShowWithoutActivating))
        self.assertTrue(overlay.selection_button.isCheckable())
        self.assertEqual(overlay.selection_button.accessibleName(), "框选范围")
        hints = {
            "裁剪": "开启裁剪：在画布上拖动选区；浮窗里选「裁剪」或「置空」；Esc 退出裁剪模式",
        }
        for button, name, icon, letter in (
            (crop_button, "裁剪", "ic_fluent_crop_regular", None),
            (overlay.edc_button, "生成 EDC", None, "E"),
            (overlay.slice_dos_button, "切片内强度积分", None, "T"),
            (overlay.new_region_button, "新增框选范围", "ic_fluent_add_regular", None),
        ):
            expected_parent = (
                overlay if button is crop_button else overlay.selection_panel
            )
            self.assertIs(button.parentWidget(), expected_parent)
            self.assertEqual(button.text(), "")
            self.assertEqual(button.accessibleName(), name)
            self.assertEqual(button.toolTip(), hints.get(name, name))
            self.assertEqual(button.property("fluentIconName"), icon)
            self.assertEqual(button.property("iconLetter"), letter)
            self.assertFalse(button.icon().isNull())
            self.assertEqual(button.size().width(), 28)
            self.assertEqual(button.size().height(), 26)
        self.assertEqual(export_button.accessibleName(), "导出结果")
        self.assertEqual(export_button.toolTip(), "导出结果")
        self.assertFalse(export_button.isCheckable())
        self.assertEqual(export_button.size().width(), 28)
        self.assertEqual(export_button.size().height(), 26)
        self.assertEqual(
            overlay.selection_button.property("fluentIconName"),
            "ic_fluent_select_object_regular",
        )
        self.assertFalse(overlay.selection_button.icon().isNull())

    def test_letter_tool_icons_have_visible_pixels_after_theme_refresh(self):
        parent, overlay, _buttons = self.make_overlay()

        theme.apply_widget_theme(parent)

        for button, letter in (
            (overlay.edc_button, "E"),
            (overlay.slice_dos_button, "T"),
        ):
            self.assertEqual(button.property("iconLetter"), letter)
            image = button.icon().pixmap(16, 16).toImage()
            self.assertTrue(any(
                image.pixelColor(x, y).alpha() > 0
                for x in range(image.width())
                for y in range(image.height())
            ))

    def test_selection_button_toggles_panel_and_emits_state_changes(self):
        parent, overlay, _buttons = self.make_overlay()
        parent.show()
        states = []
        overlay.selection_toggled.connect(states.append)
        overlay.selection_button.click()
        self.assertTrue(overlay.selection_button.isChecked())
        self.assertTrue(overlay.selection_panel.isVisible())
        overlay.selection_button.click()
        self.assertFalse(overlay.selection_button.isChecked())
        self.assertFalse(overlay.selection_panel.isVisible())
        self.assertEqual(states, [True, False])

        overlay.set_selection_panel_visible(True)
        overlay.set_selection_panel_visible(True)
        self.assertTrue(overlay.selection_panel.isVisible())
        self.assertEqual(states, [True, False, True])
        overlay.close_selection_panel()
        overlay.close_selection_panel()
        self.assertFalse(overlay.selection_panel.isVisible())
        self.assertEqual(states, [True, False, True, False])

        overlay.set_selection_panel_visible(True)
        overlay.hide()
        self.assertFalse(overlay.selection_panel.isVisible())
        self.assertFalse(overlay.selection_button.isChecked())
        self.assertEqual(states, [True, False, True, False, True, False])

    def test_primary_and_secondary_actions_emit_from_real_button_clicks(self):
        _parent, overlay, buttons = self.make_overlay()
        crop_button, _export_button = buttons
        actions = []
        crop_button.clicked.connect(lambda: actions.append("crop"))
        overlay.edc_requested.connect(lambda: actions.append("edc"))
        overlay.slice_dos_requested.connect(lambda: actions.append("slice_dos"))
        overlay.new_region_requested.connect(lambda: actions.append("new"))
        self.assertFalse(overlay.edc_button.isCheckable())
        self.assertFalse(overlay.slice_dos_button.isCheckable())
        self.assertFalse(overlay.new_region_button.isCheckable())
        for button in (
            crop_button,
            overlay.edc_button,
            overlay.slice_dos_button,
            overlay.new_region_button,
        ):
            button.click()
        self.assertEqual(actions, ["crop", "edc", "slice_dos", "new"])

    def test_crop_keeps_its_toggled_behavior(self):
        _parent, overlay, buttons = self.make_overlay()
        crop_button = buttons[0]
        self.assertIs(crop_button, overlay.crop_button)
        self.assertTrue(crop_button.isCheckable())
        states = []
        crop_button.toggled.connect(states.append)
        crop_button.click()
        self.assertTrue(crop_button.isChecked())
        crop_button.click()
        self.assertFalse(crop_button.isChecked())
        self.assertEqual(states, [True, False])

    def test_toolbar_no_longer_offers_a_separate_erase_button(self):
        _parent, overlay, _buttons = self.make_overlay()
        overlay.install_path_button(QPushButton("折线路径切片"))
        overlay.set_path_available(True)
        # 裁空已并入裁剪浮窗（浮窗底部「裁剪」「置空」并排），工具条不再单独暴露。
        self.assertFalse(hasattr(overlay, "erase_button"))
        layout = overlay.layout()
        names = [
            layout.itemAt(index).widget().accessibleName()
            for index in range(layout.count())
            if layout.itemAt(index).widget() is not None
        ]
        self.assertNotIn("裁空", names)
        self.assertNotIn(
            "裁空",
            [button.accessibleName() for button in overlay._density_buttons()],
        )
        # 少一个按钮后其余按钮自然上移：裁剪后紧跟导出，不留空行或占位控件。
        self.assertEqual(
            layout.indexOf(overlay.crop_button) + 1,
            layout.indexOf(overlay.export_button),
        )

    def test_overlay_uses_a_vertical_tool_group(self):
        _parent, overlay, _buttons = self.make_overlay()
        overlay.set_3d_active(True)
        self.assertIsInstance(overlay.layout(), QVBoxLayout)
        self.assertIsInstance(overlay.preset_container.layout(), QVBoxLayout)
        self.assertGreater(overlay.height(), overlay.width())

    def test_overlay_stays_inside_the_right_edge_after_resize(self):
        parent, overlay, _buttons = self.make_overlay()
        parent.show()
        overlay.set_3d_active(True)
        rect = view_rect(parent, overlay)
        self.assertEqual(rect.x() + rect.width(), parent.width() - 12)
        self.assertEqual(rect.y(), 12)
        parent.resize(420, 360)
        overlay.reposition()
        rect = view_rect(parent, overlay)
        self.assertEqual(rect.x() + rect.width(), parent.width() - 12)
        parent.resize(640, 600)
        overlay.reposition()
        self.assertFalse(overlay.preset_container.isHidden())
        self.assertEqual(overlay.crop_button.height(), 26)
        rect = view_rect(parent, overlay)
        self.assertEqual(rect.x() + rect.width(), parent.width() - 12)
        parent.resize(640, 280)
        overlay.reposition()
        self.assertTrue(overlay.preset_container.isHidden())
        self.assertEqual(overlay.crop_button.height(), 22)
        self.assertFalse(overlay.reset_button.isHidden())
        rect = view_rect(parent, overlay)
        self.assertLessEqual(rect.y() + rect.height(), parent.height() - 12)
        overlay.install_path_button(QPushButton("折线路径切片"))
        overlay.set_path_available(True)
        overlay.set_3d_active(False)
        overlay.set_return_active(True)
        parent.resize(640, 248)
        overlay.reposition()
        rect = view_rect(parent, overlay)
        self.assertLessEqual(rect.y() + rect.height(), parent.height())
        self.assertFalse(overlay.path_button.isHidden())

        parent.resize(640, 218)
        overlay.reposition()
        self.assertTrue(overlay.reset_button.isHidden())
        rect = view_rect(parent, overlay)
        self.assertLessEqual(rect.y() + rect.height(), parent.height())
        remaining_buttons = (
            overlay.switch_axes,
            overlay.switch_flip,
            overlay.rotation_button,
            overlay.path_button,
            overlay.selection_button,
            overlay.crop_button,
            overlay.export_button,
            overlay.focus_button,
        )
        for button in remaining_buttons:
            self.assertFalse(button.isHidden(), button.accessibleName())
            top = view_point(parent, button).y()
            bottom = parent.mapFromGlobal(
                button.mapToGlobal(QPoint(0, button.height()))
            ).y()
            self.assertGreaterEqual(top, 0, button.accessibleName())
            self.assertLessEqual(bottom, parent.height(), button.accessibleName())

        parent.resize(640, 600)
        overlay.reposition()
        self.assertFalse(overlay.reset_button.isHidden())
        self.assertEqual(overlay.reset_button.height(), 26)

    def test_selection_panel_repositions_left_of_button_and_stays_in_parent(self):
        parent, overlay, _buttons = self.make_overlay()
        parent.show()
        overlay.reposition()
        overlay.set_selection_panel_visible(True)
        anchor = view_point(parent, overlay.selection_button)
        panel = overlay.selection_panel
        rect = view_rect(parent, panel)
        self.assertLessEqual(rect.x() + rect.width() + 8, anchor.x())
        self.assertGreaterEqual(rect.x(), 0)
        self.assertGreaterEqual(rect.y(), 0)
        self.assertLessEqual(rect.x() + rect.width(), parent.width())
        self.assertLessEqual(rect.y() + rect.height(), parent.height())

        parent.resize(360, 90)
        overlay.reposition()
        anchor = view_point(parent, overlay.selection_button)
        rect = view_rect(parent, panel)
        self.assertLessEqual(rect.x() + rect.width() + 8, anchor.x())
        self.assertGreaterEqual(rect.x(), 0)
        self.assertGreaterEqual(rect.y(), 0)
        self.assertLessEqual(rect.x() + rect.width(), parent.width())
        self.assertLessEqual(rect.y() + rect.height(), parent.height())
        self.assertEqual(panel.layout().spacing(), 0)

    def test_toolbar_is_a_translucent_top_level_window_without_hard_clipping(self):
        parent, overlay, _buttons = self.make_overlay()
        parent.show()
        self.assertEqual(overlay.windowType(), Qt.Tool)
        self.assertTrue(overlay.windowFlags() & Qt.FramelessWindowHint)
        self.assertTrue(overlay.testAttribute(Qt.WA_TranslucentBackground))
        self.assertTrue(overlay.testAttribute(Qt.WA_ShowWithoutActivating))
        self.assertFalse(overlay.testAttribute(Qt.WA_OpaquePaintEvent))
        # 不再有任何硬裁剪：widget 遮罩与原生窗口遮罩都必须为空。
        self.assertTrue(overlay.mask().isEmpty())
        window = overlay.windowHandle()
        self.assertIsNotNone(window)
        self.assertTrue(window.mask().isEmpty())

        overlay.resize(overlay.width() + 12, overlay.height() + 24)
        self.assertTrue(overlay.mask().isEmpty())
        self.assertTrue(window.mask().isEmpty())

    def test_rounded_corners_are_transparent_with_an_antialiased_border(self):
        _parent, overlay, _buttons = self.make_overlay()
        image = QImage(overlay.size(), QImage.Format_ARGB32)
        image.fill(Qt.transparent)
        overlay.render(image)
        corners = (
            QPoint(0, 0),
            QPoint(overlay.width() - 1, 0),
            QPoint(0, overlay.height() - 1),
            QPoint(overlay.width() - 1, overlay.height() - 1),
        )
        for point in corners:
            self.assertEqual(image.pixelColor(point).alpha(), 0, point)
        border = QPoint(0, overlay.height() // 2)
        self.assertEqual(image.pixelColor(border), QColor(theme.BORDER_HEX))
        # 圆角处是 8-bit 逐像素抗锯齿：既不是纯透明也不是纯描边色。
        semi_transparent = [
            image.pixelColor(x, y).alpha()
            for x in range(8)
            for y in range(8)
            if 0 < image.pixelColor(x, y).alpha() < 255
        ]
        self.assertTrue(semi_transparent, "圆角处应有半透明抗锯齿像素")

    def test_pixels_inside_the_rounded_rect_stay_opaque(self):
        _parent, overlay, _buttons = self.make_overlay()
        image = QImage(overlay.size(), QImage.Format_ARGB32)
        image.fill(Qt.transparent)
        overlay.render(image)
        interior = overlay.rect().adjusted(8, 8, -8, -8)
        for y in range(interior.top(), interior.bottom() + 1):
            for x in range(interior.left(), interior.right() + 1):
                self.assertEqual(image.pixelColor(x, y).alpha(), 255, (x, y))

    def test_plane_buttons_create_slices_and_3d_returns_to_source(self):
        _parent, overlay, _buttons = self.make_overlay()
        overlay.set_3d_active(True)
        slices = []
        cameras = []
        returned = []
        overlay.slice_requested.connect(slices.append)
        overlay.view_preset_requested.connect(cameras.append)
        overlay.return_3d_requested.connect(lambda: returned.append(True))
        overlay.preset_buttons["xy"].click()
        self.assertEqual(slices, ["xy"])
        self.assertEqual(cameras, [])
        self.assertTrue(overlay.preset_buttons["3d"].isChecked())

        overlay.set_3d_active(False)
        overlay.set_return_active(True)
        overlay.preset_buttons["3d"].click()
        self.assertEqual(returned, [True])

    def test_view_controls_are_checkable_focusable_and_grouped_above_crop(self):
        _parent, overlay, _buttons = self.make_overlay()
        for button, name in (
            (overlay.switch_axes, "显示坐标"),
            (overlay.switch_flip, "图像翻转"),
            (overlay.rotation_button, "Z 轴旋转"),
        ):
            self.assertTrue(button.isCheckable())
            self.assertEqual(button.focusPolicy(), Qt.StrongFocus)
            self.assertEqual(button.accessibleName(), name)
            self.assertIs(button.parentWidget(), overlay.view_container)
        layout = overlay.layout()
        self.assertGreater(layout.indexOf(overlay.view_container), layout.indexOf(overlay.reset_button))
        self.assertLess(layout.indexOf(overlay.view_container), layout.indexOf(overlay.selection_button))
        self.assertLess(layout.indexOf(overlay.selection_button), layout.indexOf(overlay.crop_button))
        self.assertEqual(
            layout.indexOf(overlay.crop_button) + 1,
            layout.indexOf(overlay.export_button),
        )
        overlay.switch_axes.click()
        overlay.switch_flip.click()
        self.assertTrue(overlay.switch_axes.isChecked())
        self.assertTrue(overlay.switch_flip.isChecked())

    def test_path_button_is_inserted_before_selection_in_the_main_toolbar(self):
        _parent, overlay, _buttons = self.make_overlay()
        overlay.install_path_button(QPushButton("折线路径切片"))
        overlay.set_path_available(True)
        layout = overlay.layout()
        self.assertIs(overlay.path_button.parentWidget(), overlay)
        self.assertEqual(
            layout.indexOf(overlay.path_button) + 1,
            layout.indexOf(overlay.selection_button),
        )
        self.assertLess(layout.indexOf(overlay.selection_button), layout.indexOf(overlay.crop_button))
        self.assertLess(layout.indexOf(overlay.crop_button), layout.indexOf(overlay.export_button))

    def test_rotation_tool_highlight_tracks_visibility_instead_of_angle(self):
        parent, overlay, _buttons = self.make_overlay()
        parent.show()
        overlay.show()
        overlay.reposition()
        overlay.set_rotation_angle(-7.5)
        self.assertFalse(overlay.rotation_button.isChecked())
        self.assertIn("−7.5°", overlay.rotation_button.toolTip())

        overlay.rotation_button.click()
        self.assertTrue(overlay.rotation_panel.isVisible())
        self.assertTrue(overlay.rotation_button.isChecked())
        button_left = overlay.rotation_button.mapToGlobal(QPoint(0, 0)).x()
        self.assertLess(overlay.rotation_panel.x() + overlay.rotation_panel.width(), button_left)
        overlay.rotation_button.click()
        self.assertFalse(overlay.rotation_panel.isVisible())
        self.assertFalse(overlay.rotation_button.isChecked())

        overlay.rotation_button.click()
        QTest.keyClick(overlay.rotation_panel, Qt.Key_Escape)
        self.assertFalse(overlay.rotation_panel.isVisible())
        self.assertFalse(overlay.rotation_button.isChecked())
        overlay.rotation_button.click()
        overlay.rotation_panel.zero_button.click()
        self.assertTrue(overlay.rotation_panel.isVisible())
        self.assertTrue(overlay.rotation_button.isChecked())
        overlay.close_rotation_panel(commit=False)
        overlay.set_rotation_angle(0)
        self.assertFalse(overlay.rotation_button.isChecked())

    def test_suppressed_rotation_click_keeps_hidden_button_unchecked(self):
        parent, overlay, _buttons = self.make_overlay()
        parent.show()
        overlay._suppress_rotation_click = True

        overlay.rotation_button.click()

        self.assertFalse(overlay.rotation_panel.isVisible())
        self.assertFalse(overlay.rotation_button.isChecked())
        self.assertFalse(overlay._suppress_rotation_click)

    @staticmethod
    def _global_rect(widget):
        return QRect(widget.mapToGlobal(QPoint(0, 0)), widget.size())

    def _assert_panels_do_not_overlap(self, overlay, *popups):
        panels = [overlay.rotation_panel, overlay.selection_panel, *popups]
        rects = [self._global_rect(panel) for panel in panels if panel.isVisible()]
        for index, rect in enumerate(rects):
            for other in rects[index + 1:]:
                self.assertFalse(rect.intersects(other), (rect, other))

    def _assert_panels_stay_on_screen(self, overlay):
        anchor = overlay.rotation_button.mapToGlobal(QPoint(0, 0))
        screen = QApplication.screenAt(anchor) or QApplication.primaryScreen()
        available = screen.availableGeometry()
        self.assertTrue(available.contains(self._global_rect(overlay.rotation_panel)))
        self.assertTrue(available.contains(self._global_rect(overlay.selection_panel)))
        parent = overlay.parentWidget()
        self.assertTrue(self._global_rect(parent).contains(self._global_rect(overlay.selection_panel)))

    def test_rotation_and_selection_panels_coexist_in_both_open_orders(self):
        parent, overlay, _buttons = self.make_overlay()
        parent.show()
        overlay.show()
        overlay.reposition()

        for order in (("selection", "rotation"), ("rotation", "selection")):
            with self.subTest(order=order):
                overlay.close_rotation_panel(commit=False)
                overlay.close_selection_panel()
                for tool in order:
                    if tool == "selection":
                        overlay.selection_button.click()
                    else:
                        overlay.rotation_button.click()
                self.assertTrue(overlay.selection_panel.isVisible())
                self.assertTrue(overlay.selection_button.isChecked())
                self.assertTrue(overlay.rotation_panel.isVisible())
                self.assertTrue(overlay.rotation_button.isChecked())
                self._assert_panels_do_not_overlap(overlay)
                self._assert_panels_stay_on_screen(overlay)

    def test_external_click_and_selection_tool_do_not_dismiss_rotation(self):
        parent, overlay, _buttons = self.make_overlay()
        outside = QPushButton("画布", parent)
        outside.setGeometry(20, 20, 100, 30)
        parent.show()
        overlay.show()
        overlay.reposition()
        overlay.rotation_button.click()

        QTest.mouseClick(outside, Qt.LeftButton)
        QApplication.processEvents()

        self.assertTrue(overlay.rotation_panel.isVisible())
        self.assertTrue(overlay.rotation_button.isChecked())
        overlay.selection_button.click()
        self.assertTrue(overlay.selection_panel.isVisible())
        self.assertTrue(overlay.rotation_panel.isVisible())

        QTest.keyClick(overlay.rotation_panel, Qt.Key_Escape)
        self.assertFalse(overlay.rotation_panel.isVisible())
        self.assertFalse(overlay.rotation_button.isChecked())
        overlay.rotation_button.click()
        overlay.rotation_button.click()
        self.assertFalse(overlay.rotation_panel.isVisible())
        self.assertFalse(overlay.rotation_button.isChecked())

        overlay.rotation_button.click()
        overlay.hide()
        self.assertFalse(overlay.rotation_panel.isVisible())
        self.assertFalse(overlay.selection_panel.isVisible())
        self.assertFalse(overlay.rotation_button.isChecked())

    def test_visible_panels_avoid_a_crop_popup_opened_later(self):
        parent, overlay, _buttons = self.make_overlay()
        available = QApplication.primaryScreen().availableGeometry()
        parent.resize(min(560, available.width() - 40), min(420, available.height() - 40))
        parent.move(available.topLeft() + QPoint(10, 10))
        parent.show()
        overlay.show()
        overlay.reposition()
        overlay.rotation_button.click()
        crop_popup = QFrame(None, Qt.Tool | Qt.FramelessWindowHint)
        crop_popup.setObjectName("crop_popup")
        crop_popup.resize(min(180, available.width() // 5), min(140, available.height() // 4))
        crop_popup.move(overlay.rotation_panel.pos())
        self.addCleanup(crop_popup.deleteLater)

        crop_popup.show()
        QTest.qWait(0)
        self.assertTrue(crop_popup.isVisible())
        self._assert_panels_do_not_overlap(overlay, crop_popup)

        overlay.selection_button.click()
        self._assert_panels_do_not_overlap(overlay, crop_popup)
        self._assert_panels_stay_on_screen(overlay)

        parent.resize(min(460, available.width()), min(320, available.height()))
        parent.move(
            available.right() - parent.width() + 1,
            available.bottom() - parent.height() + 1,
        )
        overlay.reposition()
        self._assert_panels_do_not_overlap(overlay, crop_popup)
        self._assert_panels_stay_on_screen(overlay)

    def test_visible_panels_avoid_a_selection_box_popup_opened_later(self):
        parent, overlay, _buttons = self.make_overlay()
        available = QApplication.primaryScreen().availableGeometry()
        parent.resize(min(560, available.width() - 40), min(420, available.height() - 40))
        parent.move(available.topLeft() + QPoint(10, 10))
        parent.show()
        overlay.show()
        overlay.reposition()
        overlay.rotation_button.click()
        selection_popup = QFrame(None, Qt.Tool | Qt.FramelessWindowHint)
        selection_popup.setObjectName("selection_box_popup")
        selection_popup.resize(min(180, available.width() // 5), min(140, available.height() // 4))
        selection_popup.move(overlay.rotation_panel.pos())
        self.addCleanup(selection_popup.deleteLater)

        selection_popup.show()
        QTest.qWait(0)
        self.assertTrue(selection_popup.isVisible())
        # 框选浮窗打开同样要触发重排：旋钮浮层让开它，不压在它上面接走点击。
        self._assert_panels_do_not_overlap(overlay, selection_popup)

        overlay.selection_button.click()
        self._assert_panels_do_not_overlap(overlay, selection_popup)
        self._assert_panels_stay_on_screen(overlay)

        parent.resize(min(460, available.width()), min(320, available.height()))
        parent.move(
            available.right() - parent.width() + 1,
            available.bottom() - parent.height() + 1,
        )
        overlay.reposition()
        self._assert_panels_do_not_overlap(overlay, selection_popup)
        self._assert_panels_stay_on_screen(overlay)

    def test_timeline_state_round_trip_drives_the_same_overlay_controls(self):
        from bandscope.ui.timeline_bar import TimelineBar

        _parent, overlay, _buttons = self.make_overlay()
        bar = TimelineBar(view_controls=overlay)
        self.addCleanup(bar.deleteLater)
        self.assertIs(bar.switch_axes, overlay.switch_axes)
        self.assertIs(bar.switch_flip, overlay.switch_flip)
        self.assertIs(bar.edit_rotation, overlay.edit_rotation)
        previews = []
        commits = []
        overlay.rotation_preview.connect(previews.append)
        overlay.rotation_committed.connect(commits.append)

        bar.restore_state({"switch_axes": True, "switch_flip": True, "rotation_angle": -7.5})

        self.assertEqual(bar.export_state(), {
            "switch_axes": True,
            "switch_flip": True,
            "rotation_angle": -7.5,
        })
        self.assertEqual(overlay.rotation_panel.dial.angle(), -7.5)
        self.assertEqual(previews, [])
        self.assertEqual(commits, [])

    def test_focus_mode_updates_the_existing_button_and_3d_state(self):
        _parent, overlay, _buttons = self.make_overlay()
        overlay.set_3d_active(False)
        self.assertFalse(overlay.reset_button.isEnabled())
        overlay.set_3d_active(True)
        self.assertTrue(overlay.reset_button.isEnabled())
        overlay.set_focus_mode(True)
        self.assertTrue(overlay.focus_button.isChecked())
        self.assertIn("恢复", overlay.focus_button.toolTip())
        overlay.set_focus_mode(False)
        self.assertFalse(overlay.focus_button.isChecked())

    def test_focus_tooltip_describes_zoom_instead_of_hiding_sidebars(self):
        _parent, overlay, _buttons = self.make_overlay()
        self.assertIn("放大", overlay.focus_button.toolTip())
        self.assertNotIn("侧栏", overlay.focus_button.toolTip())
        overlay.set_focus_mode(True)
        self.assertIn("恢复多视图", overlay.focus_button.toolTip())

    def test_focus_tool_can_be_hidden_for_a_single_view(self):
        parent, overlay, _buttons = self.make_overlay()
        parent.show()
        overlay.reposition()
        self.assertFalse(overlay.focus_button.isHidden())
        self.assertFalse(overlay._focus_separator.isHidden())

        overlay.set_focus_available(False)

        self.assertTrue(overlay.focus_button.isHidden())
        self.assertTrue(overlay._focus_separator.isHidden())
        # 收起后重新排布（含紧凑态）也不会把它放回来。
        overlay.reposition()
        self.assertTrue(overlay.focus_button.isHidden())
        self.assertTrue(overlay._focus_separator.isHidden())
        # 收起期间宿主同步放大状态：只改勾选，不改可见性。
        overlay.set_focus_mode(True)
        self.assertTrue(overlay.focus_button.isChecked())
        self.assertTrue(overlay.focus_button.isHidden())

        overlay.set_focus_available(True)

        self.assertFalse(overlay.focus_button.isHidden())
        self.assertFalse(overlay._focus_separator.isHidden())


class CanvasToolOverlayFocusTests(unittest.TestCase):
    """每套工具条自建按钮、可拖动且不出所属视图、只在聚焦视图显示并淡入淡出、状态记忆。"""

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def make_overlay(self, size=(800, 600)):
        parent = QWidget()
        parent.resize(*size)
        overlay = CanvasToolOverlay(parent)
        self.addCleanup(parent.deleteLater)
        return parent, overlay

    def test_two_overlays_own_separate_primary_buttons(self):
        _first_parent, first = self.make_overlay()
        _second_parent, second = self.make_overlay()
        for name in ("crop_button", "export_button"):
            self.assertIsNot(getattr(first, name), getattr(second, name))
            self.assertIs(getattr(first, name).parentWidget(), first)
            self.assertIs(getattr(second, name).parentWidget(), second)

    @staticmethod
    def _send_mouse(widget, kind, local, global_pos, *, button=Qt.LeftButton, buttons=Qt.LeftButton):
        # 显式发事件：QTest.mouseMove 依赖平台光标，离屏环境下不一定送达。
        event = QMouseEvent(kind, local, global_pos, button, buttons, Qt.NoModifier)
        QApplication.sendEvent(widget, event)

    def test_dragging_by_the_handle_moves_the_overlay_inside_the_view(self):
        parent, overlay = self.make_overlay()
        parent.show()
        overlay.set_3d_active(True)
        overlay.reposition()
        before = overlay.pos()
        handle = overlay.drag_handle
        center = QPoint(handle.width() // 2, handle.height() // 2)
        start = handle.mapToGlobal(center)

        self._send_mouse(handle, QEvent.MouseButtonPress, center, start)
        self._send_mouse(
            handle, QEvent.MouseMove, center, start + QPoint(-120, 60),
            button=Qt.NoButton,
        )
        self._send_mouse(
            handle, QEvent.MouseButtonRelease, center, start + QPoint(-120, 60),
            buttons=Qt.NoButton,
        )

        self.assertNotEqual(overlay.pos(), before)
        # 位置记忆是视图内相对坐标；浮窗自身坐标是全局的。
        self.assertEqual(view_point(parent, overlay), overlay.user_position())
        self.assertTrue(parent.rect().contains(view_rect(parent, overlay)))

    def test_dragging_far_outside_is_clamped_to_the_view(self):
        parent, overlay = self.make_overlay()
        parent.show()
        overlay.set_3d_active(True)
        overlay.reposition()
        handle = overlay.drag_handle
        start = handle.mapToGlobal(QPoint(2, 2))

        self._send_mouse(handle, QEvent.MouseButtonPress, QPoint(2, 2), start)
        self._send_mouse(
            handle, QEvent.MouseMove, QPoint(2, 2), start + QPoint(-5000, -5000),
            button=Qt.NoButton,
        )
        self._send_mouse(
            handle, QEvent.MouseButtonRelease, QPoint(2, 2), start + QPoint(-5000, -5000),
            buttons=Qt.NoButton,
        )

        self.assertEqual(view_point(parent, overlay), QPoint(0, 0))
        self.assertTrue(parent.rect().contains(view_rect(parent, overlay)))

    def test_dragging_from_the_frame_background_also_moves_the_overlay(self):
        parent, overlay = self.make_overlay()
        parent.show()
        overlay.set_3d_active(True)
        overlay.reposition()
        before = overlay.pos()
        start = overlay.mapToGlobal(QPoint(1, 1))

        self._send_mouse(overlay, QEvent.MouseButtonPress, QPoint(1, 1), start)
        self._send_mouse(
            overlay, QEvent.MouseMove, QPoint(1, 1), start + QPoint(-40, 30),
            button=Qt.NoButton,
        )
        self._send_mouse(
            overlay, QEvent.MouseButtonRelease, QPoint(1, 1), start + QPoint(-40, 30),
            buttons=Qt.NoButton,
        )

        self.assertNotEqual(overlay.pos(), before)

    def test_user_position_is_reclamped_when_the_view_shrinks(self):
        parent, overlay = self.make_overlay()
        parent.show()
        overlay.set_3d_active(True)
        overlay.reposition()
        overlay.set_user_position(QPoint(700, 100))
        overlay.reposition()
        self.assertEqual(overlay.user_position(), QPoint(700, 100))

        parent.resize(300, 500)
        QApplication.processEvents()

        self.assertTrue(parent.rect().contains(view_rect(parent, overlay)))
        self.assertNotEqual(overlay.user_position(), QPoint(700, 100))

    def test_double_click_on_the_handle_resets_to_the_default_position(self):
        parent, overlay = self.make_overlay()
        parent.show()
        overlay.set_3d_active(True)
        overlay.reposition()
        overlay.set_user_position(QPoint(100, 100))
        overlay.reposition()
        handle = overlay.drag_handle
        center = QPoint(handle.width() // 2, handle.height() // 2)

        self._send_mouse(
            handle, QEvent.MouseButtonDblClick, center, handle.mapToGlobal(center)
        )

        self.assertIsNone(overlay.user_position())
        rect = view_rect(parent, overlay)
        self.assertEqual(rect.x() + rect.width(), parent.width() - 12)

    def test_losing_focus_hides_overlay_and_panels_without_toggling_selection(self):
        parent, overlay = self.make_overlay()
        parent.show()
        overlay.set_3d_active(True)
        overlay.reposition()
        states = []
        overlay.selection_toggled.connect(states.append)
        overlay.set_selection_panel_visible(True)
        self.assertTrue(overlay.selection_panel.isVisible())

        overlay.set_focused(False, animate=False)

        self.assertFalse(overlay.is_focused())
        self.assertFalse(overlay.isVisible())
        self.assertFalse(overlay.selection_panel.isVisible())
        self.assertFalse(overlay.selection_button.isChecked())
        self.assertEqual(states, [True])

        overlay.set_focused(True, animate=False)

        self.assertTrue(overlay.is_focused())
        self.assertTrue(overlay.isVisible())

    @staticmethod
    def _wait_until(predicate, timeout_ms=3000):
        # 动画靠事件循环推进：轮询等它落定，别只等一个固定时长。
        waited = 0
        while waited < timeout_ms and not predicate():
            QTest.qWait(50)
            waited += 50
        return predicate()

    def test_animated_focus_change_settles_in_the_same_state(self):
        parent, overlay = self.make_overlay()
        parent.show()
        overlay.reposition()

        overlay.set_focused(False)
        self.assertTrue(self._wait_until(lambda: not overlay.isVisible()))

        overlay.set_focused(True)
        self.assertTrue(self._wait_until(lambda: overlay.isVisible()))
        # 稳态完全不透明，且不再挂任何图形特效。
        self.assertTrue(self._wait_until(lambda: overlay.windowOpacity() == 1.0))
        self.assertIsNone(overlay.graphicsEffect())

    def test_state_round_trip_restores_buttons_position_and_panels(self):
        parent, overlay = self.make_overlay()
        parent.show()
        overlay.set_3d_active(True)
        overlay.reposition()
        overlay.crop_button.setChecked(True)
        overlay.crop_button.setEnabled(False)
        overlay.set_user_position(QPoint(120, 40))
        overlay.reposition()
        overlay.set_selection_panel_visible(True)

        state = overlay.capture_state()

        self.assertEqual(state["position"], QPoint(120, 40))
        self.assertTrue(state["buttons"]["crop_button"]["checked"])
        self.assertFalse(state["buttons"]["crop_button"]["enabled"])
        self.assertTrue(state["selection_panel"])
        # 页面派生与全局按钮也记下来，但恢复时不回写。
        self.assertIn("switch_flip", state["buttons"])
        self.assertIn("focus_button", state["buttons"])

        other_parent, other = self.make_overlay()
        other_parent.show()
        other.set_3d_active(True)
        other.reposition()
        emitted = []
        other.selection_toggled.connect(emitted.append)

        other.restore_state(state)

        self.assertTrue(other.crop_button.isChecked())
        # 存档里记下的可用性一并恢复（全程屏蔽信号，宿主不受打扰）。
        self.assertFalse(other.crop_button.isEnabled())
        self.assertEqual(other.user_position(), QPoint(120, 40))
        self.assertTrue(other.selection_panel.isVisible())
        self.assertEqual(emitted, [])

    def test_restore_without_reopen_keeps_panels_closed(self):
        parent, overlay = self.make_overlay()
        parent.show()
        overlay.set_3d_active(True)
        overlay.reposition()
        overlay.set_selection_panel_visible(True)
        state = overlay.capture_state()

        other_parent, other = self.make_overlay()
        other_parent.show()
        other.set_3d_active(True)
        other.reposition()
        other.restore_state(state, reopen_panels=False)

        self.assertFalse(other.selection_panel.isVisible())

    def test_capture_state_of_a_fresh_overlay_has_no_position(self):
        parent, overlay = self.make_overlay()
        parent.show()
        overlay.reposition()

        state = overlay.capture_state()

        self.assertIsNone(state["position"])
        self.assertFalse(state["selection_panel"])
        self.assertFalse(state["rotation_panel"])
        for name in ("crop_button", "export_button", "selection_button",
                     "rotation_button", "switch_axes", "switch_flip", "focus_button",
                     "reset_button", "3d", "xy", "xz", "yz"):
            self.assertIn(name, state["buttons"])
            self.assertIn("checked", state["buttons"][name])
            self.assertIn("enabled", state["buttons"][name])

    def test_losing_focus_closes_the_rotation_panel(self):
        parent, overlay = self.make_overlay()
        parent.show()
        overlay.set_3d_active(True)
        overlay.reposition()
        overlay.rotation_button.click()
        self.assertTrue(overlay.rotation_panel.isVisible())

        overlay.set_focused(False, animate=False)

        self.assertFalse(overlay.rotation_panel.isVisible())
        self.assertFalse(overlay.rotation_button.isChecked())

    def test_restore_state_reopens_the_rotation_panel(self):
        parent, overlay = self.make_overlay()
        parent.show()
        overlay.set_3d_active(True)
        overlay.reposition()
        overlay.rotation_button.click()
        self.assertTrue(overlay.rotation_panel.isVisible())
        state = overlay.capture_state()
        self.assertTrue(state["rotation_panel"])

        other_parent, other = self.make_overlay()
        other_parent.show()
        other.set_3d_active(True)
        other.reposition()
        other.restore_state(state)

        self.assertTrue(other.rotation_panel.isVisible())
        self.assertTrue(other.rotation_button.isChecked())

    def test_focusing_a_hidden_view_does_not_leak_a_floating_overlay(self):
        parent, overlay = self.make_overlay()

        overlay.set_focused(True, animate=False)

        self.assertTrue(overlay.is_focused())
        self.assertFalse(overlay.isVisible())

        parent.show()
        QApplication.processEvents()

        self.assertTrue(overlay.isVisible())

    def test_moving_the_host_window_keeps_the_overlay_attached(self):
        parent, overlay = self.make_overlay()
        parent.show()
        overlay.set_3d_active(True)
        overlay.reposition()
        before = view_point(parent, overlay)

        parent.move(parent.pos() + QPoint(40, 30))
        QApplication.processEvents()

        self.assertEqual(view_point(parent, overlay), before)

    def test_moving_a_nested_host_window_keeps_the_overlay_attached(self):
        # 真实结构：工具条 -> 渲染栈 -> 网格 -> 主窗口。渲染栈先建、之后才挂进主窗口，
        # 主窗口移动时只有顶层窗口收到 Move 事件，浮窗必须跟着宿主窗口走。
        host = QWidget()
        host.resize(900, 700)
        self.addCleanup(host.deleteLater)
        view = QWidget(host)
        view.setGeometry(0, 0, 800, 600)
        overlay = CanvasToolOverlay(view)
        host.show()
        QApplication.processEvents()
        overlay.set_3d_active(True)
        overlay.reposition()
        before = view_point(view, overlay)

        host.move(host.pos() + QPoint(40, 30))
        QApplication.processEvents()

        self.assertEqual(view_point(view, overlay), before)

    def test_user_position_stays_relative_to_the_view(self):
        parent, overlay = self.make_overlay()
        parent.show()
        overlay.set_3d_active(True)
        overlay.reposition()
        overlay.set_user_position(QPoint(120, 40))

        self.assertEqual(overlay.user_position(), QPoint(120, 40))
        self.assertEqual(view_point(parent, overlay), QPoint(120, 40))

        parent.move(parent.pos() + QPoint(50, 20))
        QApplication.processEvents()

        self.assertEqual(overlay.user_position(), QPoint(120, 40))
        self.assertEqual(view_point(parent, overlay), QPoint(120, 40))

    def test_remembered_position_scales_with_the_view_size(self):
        parent, overlay = self.make_overlay()
        parent.show()
        overlay.set_3d_active(True)
        overlay.reposition()
        overlay.set_user_position(QPoint(400, 300))

        parent.resize(1600, 1200)
        QApplication.processEvents()

        # 记忆是占视图宽高的比例：视图放大一倍，位置跟着放大一倍。
        self.assertEqual(overlay.user_position(), QPoint(800, 600))
        self.assertEqual(view_point(parent, overlay), QPoint(800, 600))
        self.assertTrue(parent.rect().contains(view_rect(parent, overlay)))

    def test_zoom_cycle_returns_to_the_remembered_relative_place(self):
        parent, overlay = self.make_overlay()
        parent.show()
        overlay.set_3d_active(True)
        overlay.reposition()
        # 多视图态停在右缘附近：放大 → 缩小 → 再放大。
        overlay.set_user_position(QPoint(700, 100))
        parent.resize(1600, 600)
        QApplication.processEvents()
        self.assertEqual(overlay.user_position(), QPoint(1400, 100))

        parent.resize(800, 600)
        QApplication.processEvents()
        self.assertTrue(parent.rect().contains(view_rect(parent, overlay)))

        parent.resize(1600, 600)
        QApplication.processEvents()
        # 缩小被夹到边上不改记忆：再放大回到原来的相对位置，不再停在视图中间。
        self.assertEqual(overlay.user_position(), QPoint(1400, 100))
        self.assertEqual(view_point(parent, overlay), QPoint(1400, 100))

    def test_dragged_position_scales_with_the_view_size(self):
        parent, overlay = self.make_overlay()
        parent.show()
        overlay.set_3d_active(True)
        overlay.reposition()
        handle = overlay.drag_handle
        center = QPoint(handle.width() // 2, handle.height() // 2)
        start = handle.mapToGlobal(center)
        self._send_mouse(handle, QEvent.MouseButtonPress, center, start)
        self._send_mouse(
            handle, QEvent.MouseMove, center, start + QPoint(-200, 100),
            button=Qt.NoButton,
        )
        self._send_mouse(
            handle, QEvent.MouseButtonRelease, center, start + QPoint(-200, 100),
            button=Qt.LeftButton, buttons=Qt.NoButton,
        )
        dragged = overlay.user_position()
        self.assertIsNotNone(dragged)

        parent.resize(1600, 1200)
        QApplication.processEvents()

        self.assertEqual(
            overlay.user_position(), QPoint(dragged.x() * 2, dragged.y() * 2)
        )

    def test_hidden_overlay_still_follows_the_view_size(self):
        parent, overlay = self.make_overlay()
        parent.show()
        overlay.set_3d_active(True)
        overlay.reposition()
        overlay.set_user_position(QPoint(400, 300))
        overlay.set_focused(False, animate=False)
        self.assertFalse(overlay.isVisible())

        parent.resize(1600, 1200)
        QApplication.processEvents()

        # 收起期间视图一样会缩放：记忆位置照样按新尺寸换算。
        self.assertEqual(overlay.user_position(), QPoint(800, 600))

    def test_captured_position_is_restored_by_ratio_after_the_view_resizes(self):
        parent, overlay = self.make_overlay()
        parent.show()
        overlay.set_3d_active(True)
        overlay.reposition()
        overlay.set_user_position(QPoint(700, 100))
        state = overlay.capture_state()

        parent.resize(1600, 1200)
        QApplication.processEvents()
        overlay.restore_state(state)

        self.assertEqual(overlay.user_position(), QPoint(1400, 200))

    def test_state_without_a_ratio_is_read_against_the_current_view(self):
        parent, overlay = self.make_overlay()
        parent.show()
        overlay.set_3d_active(True)
        overlay.reposition()

        overlay.restore_state({"position": QPoint(120, 40)})

        self.assertEqual(overlay.user_position(), QPoint(120, 40))
        parent.resize(1600, 1200)
        QApplication.processEvents()
        self.assertEqual(overlay.user_position(), QPoint(240, 80))

    def test_minimizing_the_host_window_hides_and_restores_the_overlay(self):
        parent, overlay = self.make_overlay()
        parent.show()
        overlay.reposition()
        self.assertTrue(overlay.isVisible())

        parent.showMinimized()
        QApplication.processEvents()

        self.assertFalse(overlay.isVisible())
        # 只是宿主窗口最小化：聚焦状态不能被改掉。
        self.assertTrue(overlay.is_focused())

        parent.showNormal()
        QApplication.processEvents()

        self.assertTrue(overlay.isVisible())

    def test_hiding_the_view_hides_panels_and_showing_restores_them(self):
        parent, overlay = self.make_overlay()
        parent.show()
        overlay.reposition()
        overlay.set_selection_panel_visible(True)
        self.assertTrue(overlay.selection_panel.isVisible())

        parent.hide()
        QApplication.processEvents()

        self.assertFalse(overlay.isVisible())
        self.assertFalse(overlay.selection_panel.isVisible())
        # 只是暂时收起：勾选状态与宿主记下的裁剪模式不能被改掉。
        self.assertTrue(overlay.selection_button.isChecked())

        parent.show()
        QApplication.processEvents()

        self.assertTrue(overlay.isVisible())
        self.assertTrue(overlay.selection_panel.isVisible())

    def test_blurred_overlay_keeps_a_reopened_rotation_panel(self):
        parent, overlay = self.make_overlay()
        parent.show()
        overlay.reposition()
        overlay.set_focused(False, animate=False)
        # 失焦后宿主（或脚本）重新打开旋钮面板：之后的显隐同步不能把它收掉，
        # 面板的 hideEvent 会取消正在进行的拖动。
        overlay.rotation_button.click()
        self.assertTrue(overlay.rotation_panel.isVisible())

        overlay._sync_visibility()

        self.assertTrue(overlay.rotation_panel.isVisible())
        self.assertFalse(overlay.isVisible())

    def test_modal_dialog_temporarily_hides_the_overlay(self):
        parent, overlay = self.make_overlay()
        parent.show()
        overlay.reposition()
        self.assertTrue(overlay.isVisible())
        dialog = QDialog()
        dialog.setModal(True)
        self.addCleanup(dialog.deleteLater)
        observed = {}

        def probe():
            QTest.qWait(50)
            observed["modal"] = QApplication.activeModalWidget()
            observed["visible"] = overlay.isVisible()
            dialog.accept()

        QTimer.singleShot(0, probe)
        dialog.exec_()
        QApplication.processEvents()

        # 模态对话框开着时浮窗不能压在它上面；关掉后原样恢复。
        self.assertIs(observed["modal"], dialog)
        self.assertFalse(observed["visible"])
        self.assertTrue(overlay.isVisible())

    @staticmethod
    def _settle():
        for _ in range(3):
            QApplication.processEvents()

    def test_non_modal_dialog_temporarily_hides_the_overlay_and_panels(self):
        parent, overlay = self.make_overlay()
        parent.show()
        overlay.reposition()
        overlay.set_selection_panel_visible(True)
        overlay.rotation_button.click()
        self.assertTrue(overlay.isVisible())
        self.assertTrue(overlay.selection_panel.isVisible())
        self.assertTrue(overlay.rotation_panel.isVisible())

        dialog = QDialog(parent)
        self.addCleanup(dialog.deleteLater)
        dialog.show()
        self._settle()

        # 非模态对话框在前：浮窗与次级面板都要让位，不能压在它上面接走点击。
        self.assertFalse(overlay.isVisible())
        self.assertFalse(overlay.selection_panel.isVisible())
        self.assertFalse(overlay.rotation_panel.isVisible())
        # 只是让位：聚焦状态与勾选不能被改掉。
        self.assertTrue(overlay.is_focused())
        self.assertTrue(overlay.selection_button.isChecked())

        dialog.close()
        self._settle()

        self.assertTrue(overlay.isVisible())
        self.assertTrue(overlay.selection_panel.isVisible())
        self.assertTrue(overlay.rotation_panel.isVisible())

    def test_restore_state_while_a_dialog_is_in_front_defers_panels(self):
        parent, overlay = self.make_overlay()
        parent.show()
        overlay.reposition()
        dialog = QDialog(parent)
        self.addCleanup(dialog.deleteLater)
        dialog.show()
        self._settle()

        overlay.restore_state({"selection_panel": True, "rotation_panel": True})

        self.assertFalse(overlay.selection_panel.isVisible())
        self.assertFalse(overlay.rotation_panel.isVisible())
        # 挂起期间存档仍要记下「宿主回到前台后会展开」。
        state = overlay.capture_state()
        self.assertTrue(state["selection_panel"])
        self.assertTrue(state["rotation_panel"])

        dialog.close()
        self._settle()

        self.assertTrue(overlay.selection_panel.isVisible())
        self.assertTrue(overlay.rotation_panel.isVisible())

    def test_focus_request_while_a_dialog_is_in_front_keeps_the_overlay_hidden(self):
        parent, overlay = self.make_overlay()
        parent.show()
        overlay.reposition()
        dialog = QDialog(parent)
        self.addCleanup(dialog.deleteLater)
        dialog.show()
        self._settle()

        overlay.set_focused(True)
        self.assertFalse(overlay.isVisible())
        overlay.reposition()
        self.assertFalse(overlay.isVisible())

        dialog.close()
        self._settle()

        self.assertTrue(overlay.isVisible())

    def test_half_typed_rotation_angle_is_not_committed_when_a_dialog_opens(self):
        parent, overlay = self.make_overlay()
        parent.show()
        overlay.reposition()
        overlay.rotation_button.click()
        commits = []
        overlay.rotation_committed.connect(commits.append)
        overlay.edit_rotation.lineEdit().setText("12.5")
        self.assertTrue(overlay.rotation_panel.isVisible())

        dialog = QDialog(parent)
        self.addCleanup(dialog.deleteLater)
        dialog.show()
        self._settle()

        # 打开对话框只是让位，不能替用户提交输入框里没写完的角度。
        self.assertFalse(overlay.rotation_panel.isVisible())
        self.assertEqual(commits, [])
        self.assertFalse(overlay.rotation_panel._editor_dirty)


if __name__ == "__main__":
    unittest.main()
