"""Unbounded 3D selection drafts survive widget callbacks and page refreshes."""
import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pyvista as pv
import vtk
from PyQt5.QtCore import QEvent, QPoint, Qt
from PyQt5.QtGui import QMouseEvent
from PyQt5.QtWidgets import QApplication, QWidget

from bandscope.app.crop_integration import CROP_BOX_KEY
from bandscope.app.refactored_app import My3DAnalyzer, _cjk_font_file
from bandscope.core.analyzer_core import AnalyzerCore
from bandscope.core.crop_model import apply_selection
from bandscope.rendering.refresh_pipeline import RenderQuality
from bandscope.ui.crop_controls import CropController
from bandscope.ui.selection_box_controls import SelectionBoxController
from tests.support.environment import requires_opengl


class CropBoxBoundsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.parent = QWidget()
        self.controller = CropController(self.parent)
        self.selection_controller = SelectionBoxController(self.parent)
        self.core = AnalyzerCore()
        self.core.coords = {"X": np.array([-2., -1., 1., 4.]),
                            "Y": np.arange(5.), "E": np.array([-3., -2., -.5, 0., .2, 1.])}
        self.core.raw_data = np.arange(120.).reshape(4, 5, 6)
        self.context = dict(view="3d", data=self.core.raw_data[1:3, 1:4, 1:5],
                            coords=self.core.coords, data_bounds=(1, 2, 1, 3, 1, 4), full_shape=(4, 5, 6))
        self.analyzer = My3DAnalyzer.__new__(My3DAnalyzer)
        self.analyzer.core = self.core
        self.analyzer._full_domain_spatial_shape = lambda: (4, 5, 6)
        self.analyzer.crop_controller = self.controller
        self.analyzer.selection_controller = self.selection_controller
        self.analyzer.current_render_context = self.context
        self.analyzer._box_interacting = False
        self.analyzer._orig_volume_opacity = None
        self.flip = SimpleNamespace(checked=False)
        self.flip.isChecked = lambda: self.flip.checked
        self.analyzer.timeline_bar = SimpleNamespace(switch_flip=self.flip)
        self.controller.activate("roi", self.context)
        self.controller.enabled = True
        self.controller.ensure_draft()

    def use_selection_tool(self, count=1):
        """切到框选工具：裁剪关、框选开，这一页补 count 个带编号的盒框。"""
        self.controller.enabled = False
        self.controller.popup.hide()
        self.selection_controller.enabled = True
        self.selection_controller.activate("roi", self.context)
        ids = []
        while len(self.selection_controller.entries_for_page()) < count:
            ids.append(self.selection_controller.add_selection())
        return ids

    def tearDown(self):
        self.parent.close()
        self.parent.deleteLater()

    def drag(self, bounds):
        render = self.core.logical_to_render_bounds(bounds, (4, 5, 6), clamp=False)
        self.analyzer._sync_slice_edits_from_render_bounds(render)
        return render

    def test_drag_outside_current_roi_survives_refresh(self):
        bounds = (0, 3, 0, 4, 0, 5)
        render = self.drag(bounds)
        self.controller.activate("roi", self.context)
        np.testing.assert_allclose(self.analyzer._get_render_bounds_for_box(), render)
        np.testing.assert_allclose(self.analyzer._crop_logical_bounds(), bounds)
        result = apply_selection(self.context, self.controller.selection)
        np.testing.assert_array_equal(result["data"], self.context["data"])
        self.assertEqual(result["data_bounds"], self.context["data_bounds"])

    def test_drag_beyond_full_domain_then_back_for_both_energy_directions_and_flips(self):
        original = self.core.coords["E"].copy()
        for energy in (original, original[::-1]):
            self.core.coords["E"] = energy
            for flipped in (False, True):
                with self.subTest(descending=energy[0] > energy[-1], flipped=flipped):
                    self.flip.checked = flipped
                    outside = (-1, 4, -2, 6, -1, 6)
                    render = self.drag(outside)
                    np.testing.assert_allclose(self.analyzer._crop_logical_bounds(), outside)
                    np.testing.assert_allclose(self.analyzer._get_render_bounds_for_box(), render)
                    self.controller.activate("roi", self.context, e_flip=flipped)
                    np.testing.assert_allclose(self.analyzer._get_render_bounds_for_box(), render)
                    inside = (1.2, 1.8, 1.5, 2.5, 2, 3)
                    self.drag(inside)
                    np.testing.assert_allclose(self.analyzer._crop_logical_bounds(), inside)

    def test_numeric_edits_outside_domain_survive_initial_widget_callback(self):
        physical = (-3, 7, -2, 6, -4, 1.8)
        for edit, value in zip(self.controller.popup.edits, physical):
            edit.setText(str(value))
        self.assertTrue(self.controller.commit_edits())

        def add_box_widget(callback, bounds, **kwargs):
            widget = vtk.vtkBoxWidget()
            widget.SetPlaceFactor(kwargs["factor"])
            widget.PlaceWidget(bounds)
            poly = vtk.vtkPolyData()
            widget.GetPolyData(poly)
            callback(SimpleNamespace(bounds=poly.GetBounds()))
            return widget

        self.analyzer._can_show_interactive_box = lambda: True
        self.analyzer._box_bounds_signature = None
        self.analyzer._restore_volume_opacity_if_dimmed = Mock()
        self.analyzer._dim_current_volume = Mock()
        self.analyzer.plotter = SimpleNamespace(clear_box_widgets=Mock(), add_box_widget=add_box_widget)
        self.analyzer._rebuild_interactive_box()
        np.testing.assert_allclose(self.controller.selection.bounds, physical)
        self.analyzer._rebuild_interactive_box()
        self.analyzer.plotter.clear_box_widgets.assert_not_called()
        self.assertEqual(len(self.analyzer._crop_box_widgets), 1)

    @requires_opengl
    def test_real_vtk_boxes_have_visible_overlay_props_and_native_activation(self):
        plotter = pv.Plotter(off_screen=True, window_size=(320, 240))
        plotter.add_volume(self.core.raw_data, cmap="magma")
        self.addCleanup(plotter.close)
        self.analyzer.plotter = plotter
        self.analyzer._can_show_interactive_box = lambda: True
        self.analyzer._dim_current_volume = Mock()
        self.analyzer._box_interacting = False
        first, second = self.use_selection_tool(2)
        self.assertEqual(self.selection_controller.active_selection_id, second)

        self.analyzer._rebuild_interactive_box()

        widgets = list(plotter.box_widgets)
        self.assertEqual(len(widgets), 2)
        self.assertTrue(all(widget.GetEnabled() for widget in widgets))
        overlay = self.analyzer._crop_box_renderer
        self.assertIsNotNone(overlay)
        self.assertTrue(overlay.GetInteractive())
        self.assertEqual(overlay.GetActiveCamera(), plotter.renderer.GetActiveCamera())
        props = overlay.GetViewProps()
        props.InitTraversal()
        visible_bounds = []
        for _ in range(props.GetNumberOfItems()):
            prop = props.GetNextProp()
            if prop.GetVisibility() and prop.GetBounds() is not None:
                visible_bounds.append(tuple(prop.GetBounds()))
        for widget in widgets:
            poly = vtk.vtkPolyData()
            widget.GetPolyData(poly)
            self.assertTrue(any(
                np.allclose(poly.GetBounds(), bounds, rtol=1e-7, atol=1e-7)
                for bounds in visible_bounds
            ))

        for selection_id, widget in zip((first, second), widgets):
            widget.InvokeEvent("InteractionEvent")
            self.assertEqual(self.selection_controller.active_selection_id, selection_id)
            widget.InvokeEvent("EndInteractionEvent")

    def test_page_switch_and_energy_flip_preserve_outside_geometry(self):
        bounds = (-1, 4, -2, 6, -1, 6)
        render = self.drag(bounds)
        for flipped in (True, False, True):
            self.controller.activate("other", self.context)
            self.flip.checked = flipped
            self.controller.activate("roi", self.context, e_flip=flipped)
            np.testing.assert_allclose(self.analyzer._get_render_bounds_for_box(), render)

    def test_flip_handler_keeps_box_instead_of_replacing_it_with_axis_slab(self):
        render = self.drag((-1, 4, -2, 6, -1, 6))
        self.analyzer.base_raw_data = self.core.raw_data
        self.analyzer._refresh_core_display_state = Mock()
        self.analyzer.update_ax_slider_range = Mock()
        self.analyzer.sync_ax_sliders_to_box = Mock()
        self.analyzer._persist_axis_interval_for_current_page = Mock()
        self.analyzer.global_refresh = Mock()
        for flipped in (True, False):
            self.flip.checked = flipped
            self.analyzer.on_toggle_e_flip(flipped)
            self.assertEqual(self.controller.selection.e_flip, flipped)
            np.testing.assert_allclose(self.analyzer._get_render_bounds_for_box(), render)
        self.analyzer.sync_ax_sliders_to_box.assert_not_called()

    def test_fully_outside_crop_is_empty_and_erase_keeps_data(self):
        self.drag((-3, -1, 0, 4, 0, 5))
        selection = self.controller.selection
        self.assertTrue(apply_selection(self.context, selection)["crop_empty"])
        erased = apply_selection(self.context, replace(selection, operation="erase"))
        np.testing.assert_array_equal(erased["data"], self.context["data"])
        np.testing.assert_allclose(self.analyzer._crop_logical_bounds(), (-3, -1, 0, 4, 0, 5))

    def test_partial_overlap_crops_and_erases_only_available_samples(self):
        for flipped in (False, True):
            self.flip.checked = flipped
            self.drag((-1, 1, -1, 2, -1, 3))
            cropped = apply_selection(self.context, self.controller.selection)
            np.testing.assert_array_equal(cropped["data"], self.context["data"][:1, :2, :3])
            erased = apply_selection(self.context, replace(self.controller.selection, operation="erase"))
            expected = self.context["data"].copy()
            expected[:1, :2, :3] = np.nan
            np.testing.assert_equal(erased["data"], expected)

    def test_volume_redim_guard_accepts_uninitialized_widget_host(self):
        host = My3DAnalyzer.__new__(My3DAnalyzer)
        data = np.ones((2, 2, 2), dtype=np.float32)
        spec = SimpleNamespace(page_id="home", page_kind="home", params={})
        context = {"view": "3d", "data": data, "coords": {}}
        host.left_workspace = SimpleNamespace(current_spec=lambda: spec)
        host.core = SimpleNamespace(raw_data=data, coords={})
        host.current_render_context = None
        host.left_display_stack = Mock()
        host.plot_coordinate_tooltip = Mock()
        host.ax_2d = Mock()
        host.page_render = SimpleNamespace(
            get_display_style=lambda: {"opacity_mode": "linear"},
            get_selected_cmap=lambda: "magma",
        )
        host.timeline_bar = SimpleNamespace(
            switch_axes=SimpleNamespace(isChecked=lambda: False),
            switch_flip=SimpleNamespace(isChecked=lambda: False),
        )
        host.volume_session = Mock()
        host.render_quality = SimpleNamespace()
        host.rotation_angle = 0.0
        host._compute_render_context = lambda _spec: context
        host._get_display_levels = lambda: (0.0, 1.0)
        host._current_transfer_signature = lambda: ()
        host._three_d_axis_titles = lambda _spec: None
        host._enhancement_state = lambda _spec: None
        host._prepare_display_statistics = Mock(return_value=False)
        host._enhancement_display = Mock(return_value=None)
        host._plugin_render_context = lambda ctx, **_kwargs: (ctx, None)
        host._can_show_interactive_box = lambda: False
        host._plugin_session = lambda: None
        host._path_slices = lambda: None
        host._dim_current_volume = Mock()
        for name in (
            "_clear_axis_crop_interaction", "_reset_axis_title_interaction",
            "_activate_crop_context", "_restore_3d_camera_position",
            "_apply_pending_e_flip_camera", "_reset_volume_actor_transform",
            "_capture_3d_camera_position", "_restore_volume_opacity_if_dimmed",
            "_clear_interactive_box", "_refresh_axis_crop_interaction",
            "_sync_enhancement_controls", "_draw_enhancement_regions",
            "_set_camera_view_visible", "_sync_camera_view_controls",
        ):
            setattr(host, name, Mock())

        host._render_active_page(RenderQuality.EXACT)
        host._dim_current_volume.assert_not_called()

        host._orig_volume_opacity = object()
        host._render_active_page(RenderQuality.EXACT)
        host._dim_current_volume.assert_called_once_with()
        self.assertIsNone(host._orig_volume_opacity)

    def test_visible_crop_boxes_keep_only_main_volume_dimmed_until_forced_restore(self):
        def opacity_function(scale):
            function = vtk.vtkPiecewiseFunction()
            function.AddPoint(0.0, scale)
            function.AddPoint(100.0, scale / 2)
            return function

        def opacity_values(volume):
            function = volume.GetProperty().GetScalarOpacity()
            values = []
            for index in range(function.GetSize()):
                node = [0.0, 0.0, 0.0, 0.0]
                function.GetNodeValue(index, node)
                values.append(tuple(node[:2]))
            return values

        main_volume = vtk.vtkVolume()
        main_volume.GetProperty().SetScalarOpacity(opacity_function(1.0))
        enhancement_volume = vtk.vtkVolume()
        enhancement_volume.GetProperty().SetScalarOpacity(opacity_function(0.8))
        renderer = vtk.vtkRenderer()
        renderer.AddVolume(main_volume)
        renderer.AddVolume(enhancement_volume)
        enhancement_widget = SimpleNamespace(Off=Mock())
        box_widgets = [enhancement_widget]

        def add_box_widget(callback, bounds, **kwargs):
            widget = SimpleNamespace(Off=Mock(), PlaceWidget=Mock(), AddObserver=Mock())
            box_widgets.append(widget)
            return widget

        self.analyzer.plotter = SimpleNamespace(
            renderer=renderer,
            box_widgets=box_widgets,
            add_box_widget=add_box_widget,
            clear_box_widgets=Mock(),
        )
        self.analyzer._enhancement_box_widget = enhancement_widget
        self.analyzer._can_show_interactive_box = lambda: True
        self.analyzer._box_bounds_signature = None
        self.use_selection_tool(2)

        self.analyzer._rebuild_interactive_box()
        self.assertEqual(len(self.analyzer._crop_box_widgets), 2)
        np.testing.assert_allclose(opacity_values(main_volume), [(0.0, 0.15), (100.0, 0.075)])
        np.testing.assert_allclose(opacity_values(enhancement_volume), [(0.0, 0.8), (100.0, 0.4)])

        self.analyzer._rebuild_interactive_box()
        np.testing.assert_allclose(opacity_values(main_volume), [(0.0, 0.15), (100.0, 0.075)])
        self.analyzer._on_box_interaction_start(None, None)
        self.assertTrue(self.analyzer._box_interacting)
        self.analyzer._on_box_interaction_end(None, None)
        self.assertFalse(self.analyzer._box_interacting)
        np.testing.assert_allclose(opacity_values(main_volume), [(0.0, 0.15), (100.0, 0.075)])

        self.analyzer._restore_volume_opacity_if_dimmed()
        self.analyzer._clear_interactive_box()
        np.testing.assert_allclose(opacity_values(main_volume), [(0.0, 1.0), (100.0, 0.5)])
        np.testing.assert_allclose(opacity_values(enhancement_volume), [(0.0, 0.8), (100.0, 0.4)])
        self.assertEqual(box_widgets, [enhancement_widget])
        self.assertIs(self.analyzer._enhancement_box_widget, enhancement_widget)
        self.analyzer.plotter.clear_box_widgets.assert_not_called()

    def test_box_labels_follow_stable_ids_bounds_removal_and_clear(self):
        second = self.use_selection_tool(2)[-1]
        first = next(
            selection_id for selection_id, _selection in self.selection_controller.selections_for_page()
            if selection_id != second
        )
        box_widgets = []
        overlay = vtk.vtkRenderer()
        enhancement_actor = vtk.vtkActor()
        overlay.AddActor(enhancement_actor)

        def add_box_widget(callback, bounds, **kwargs):
            widget = SimpleNamespace(
                Off=Mock(), On=Mock(), SetCurrentRenderer=Mock(), AddObserver=Mock(),
                PlaceWidget=Mock(),
            )
            box_widgets.append(widget)
            return widget

        self.analyzer.plotter = SimpleNamespace(
            box_widgets=box_widgets,
            add_box_widget=add_box_widget,
            clear_box_widgets=Mock(side_effect=box_widgets.clear),
        )
        self.analyzer._crop_box_renderer = overlay
        self.analyzer._crop_box_overlay_renderer = lambda: overlay
        self.analyzer._can_show_interactive_box = lambda: True
        self.analyzer._dim_current_volume = Mock()
        self.analyzer._restore_volume_opacity_if_dimmed = Mock()

        self.analyzer._rebuild_interactive_box()

        labels = self.analyzer._crop_box_label_actors
        self.assertEqual(set(labels), {first, second})
        self.assertEqual(labels[first].GetInput(), f"Z{first}")
        self.assertEqual(labels[second].GetInput(), f"Z{second}")
        self.assertTrue(all(overlay.HasViewProp(actor) for actor in labels.values()))
        active_actor = labels[second]
        previous_position = active_actor.GetPosition()
        active = self.selection_controller.selection
        shifted = (active.bounds[0] + 0.5, active.bounds[1] + 0.5, *active.bounds[2:])
        self.selection_controller.update_selection(second, replace(active, bounds=shifted))

        self.analyzer._rebuild_interactive_box()

        self.assertIs(self.analyzer._crop_box_label_actors[second], active_actor)
        self.assertNotEqual(active_actor.GetPosition(), previous_position)
        first_actor = labels[first]
        self.analyzer._remove_crop_box_widget(first)
        self.assertNotIn(first, self.analyzer._crop_box_label_actors)
        self.assertFalse(overlay.HasViewProp(first_actor))

        self.analyzer._clear_interactive_box()

        self.assertEqual(self.analyzer._crop_box_label_actors, {})
        self.assertEqual(self.analyzer._crop_box_widgets, {})
        self.assertTrue(overlay.HasViewProp(enhancement_actor))
        self.assertFalse(overlay.HasViewProp(active_actor))

    def test_labels_follow_the_box_name_and_the_crop_draft_has_none(self):
        selection_id = self.use_selection_tool(1)[0]
        overlay = vtk.vtkRenderer()
        self.analyzer._crop_box_overlay_renderer = lambda: overlay
        bounds = (0.0, 1.0, 0.0, 1.0, 0.0, 1.0)

        self.analyzer._sync_crop_box_label(selection_id, bounds)
        actor = self.analyzer._crop_box_label_actors[selection_id]
        self.assertEqual(actor.GetInput(), f"Z{selection_id}")
        font_file = _cjk_font_file()
        if font_file:
            # 中文 / 希腊字母要靠系统 CJK 字体，默认字体画不出来。
            self.assertEqual(actor.GetTextProperty().GetFontFile(), font_file)

        self.selection_controller.set_name(selection_id, "Γ点")
        self.analyzer._sync_crop_box_label(selection_id, bounds)
        self.assertIs(self.analyzer._crop_box_label_actors[selection_id], actor)
        self.assertEqual(actor.GetInput(), "Γ点")

        self.selection_controller.set_name(selection_id, "")
        self.analyzer._sync_crop_box_label(selection_id, bounds)
        self.assertEqual(actor.GetInput(), f"Z{selection_id}")

        # 裁剪草稿无标号：这个键不生成任何文本 actor。
        self.analyzer._sync_crop_box_label(CROP_BOX_KEY, bounds)
        self.assertNotIn(CROP_BOX_KEY, self.analyzer._crop_box_label_actors)
    def test_box_drag_callback_updates_label_without_rebuilding_widget(self):
        selection_id = self.use_selection_tool(1)[0]
        overlay = vtk.vtkRenderer()
        self.analyzer._crop_box_renderer = overlay
        self.analyzer._crop_box_overlay_renderer = lambda: overlay
        initial_bounds = self.analyzer._get_render_bounds_for_box()
        self.analyzer._sync_crop_box_label(selection_id, initial_bounds)
        actor = self.analyzer._crop_box_label_actors[selection_id]
        initial_position = actor.GetPosition()
        dragged_bounds = (
            initial_bounds[0] + 20.0, initial_bounds[1] + 20.0,
            initial_bounds[2] + 10.0, initial_bounds[3] + 10.0,
            *initial_bounds[4:],
        )
        self.analyzer._rebuild_interactive_box = Mock()

        self.analyzer._on_crop_box_callback(
            selection_id, SimpleNamespace(bounds=dragged_bounds)
        )

        self.analyzer._rebuild_interactive_box.assert_not_called()
        self.assertNotEqual(actor.GetPosition(), initial_position)
        padding = max(
            dragged_bounds[index + 1] - dragged_bounds[index] for index in (0, 2, 4)
        ) * 0.03
        np.testing.assert_allclose(
            actor.GetPosition(),
            (
                dragged_bounds[1] + padding,
                dragged_bounds[3] + padding,
                dragged_bounds[5] + padding,
            ),
        )
        synced_position = actor.GetPosition()
        self.analyzer._crop_box_syncing_ids = {selection_id}
        self.analyzer._on_crop_box_callback(
            selection_id, SimpleNamespace(bounds=initial_bounds)
        )
        self.assertEqual(actor.GetPosition(), synced_position)

    class _OrthoRenderer:
        """正交投影替身：世界 (x, y, z) 显示在 (x, y)，屏幕深度只影响射线方向。"""

        def __init__(self):
            self.display = (0.0, 0.0, 0.0)
            self.world = (0.0, 0.0, 0.0, 1.0)
            self._query = (0.0, 0.0, 0.0)

        def SetWorldPoint(self, x, y, z, _w):
            self.world = (x, y, z, 1.0)

        def WorldToDisplay(self):
            self.display = (self.world[0], self.world[1], 0.0)

        def GetDisplayPoint(self):
            return self.display

        def SetDisplayPoint(self, x, y, z):
            self._query = (x, y, z)

        def DisplayToWorld(self):
            # 屏幕 (x, y) 沿 +z 打一条射线；z=0 是近端，z=1 是远端。
            depth = 1000.0 if self._query[2] < 0.5 else -1000.0
            self.world = (self._query[0], self._query[1], depth, 1.0)

        def GetWorldPoint(self):
            return self.world

    def _probe_widget(self, corners, handles):
        points = vtk.vtkPoints()
        for corner in corners:
            points.InsertNextPoint(*corner)
        for handle in handles:
            points.InsertNextPoint(*handle)
        while points.GetNumberOfPoints() < 15:
            points.InsertNextPoint(1.0e6, 1.0e6, 1.0e6)

        def get_poly_data(poly):
            poly.SetPoints(points)

        return SimpleNamespace(GetPolyData=get_poly_data)

    @staticmethod
    def _corners(low, high):
        """[low, high] 见方的盒框八个角（z 0..10）。"""
        return [
            (x, y, z)
            for x in (low, high)
            for y in (low, high)
            for z in (0.0, 10.0)
        ]

    def _hit_widgets(self):
        """三个盒框：小盒带中心手柄、大盒铺满画面、偏移盒只有盒体落在光标下。"""
        small = self._corners(5.0, 15.0)
        big = self._corners(0.0, 100.0)
        shifted = [
            (x, y, z) for x in (30.0, 70.0) for y in (70.0, 140.0) for z in (0.0, 10.0)
        ]
        far = [(1.0e6, 1.0e6, 1.0e6)] * 7
        return {
            1: self._probe_widget(small, [(10.0, 10.0, 5.0)] + far[1:]),
            2: self._probe_widget(big, far),
            3: self._probe_widget(shifted, far),
        }

    def _left_release(self, plotter, display_x, display_y):
        height = plotter.height()
        return QMouseEvent(
            QEvent.MouseButtonRelease,
            QPoint(int(display_x), int(height - display_y - 1)),
            Qt.LeftButton, Qt.NoButton, Qt.NoModifier,
        )

    def test_left_click_hit_tests_handles_then_edges_then_box_body(self):
        renderer = self._OrthoRenderer()
        plotter = SimpleNamespace(
            interactor=None, renderer=renderer, height=lambda: 100,
        )
        self.analyzer.plotter = plotter
        self.analyzer._crop_box_widgets = self._hit_widgets()
        hit = lambda x, y: self.analyzer._crop_box_selection_at_event(  # noqa: E731
            plotter, self._left_release(plotter, x, y))

        # 手柄优先：光标压在小盒中心手柄上，大盒的盒体也在光标下，仍选手柄所属的盒框。
        self.assertEqual(hit(10, 10), 1)
        # 棱边优先于盒体：大盒的上棱正好穿过光标，偏移盒只有盒体在下面。
        self.assertEqual(hit(50, 100), 2)
        # 只剩盒体命中：选盒体。
        self.assertEqual(hit(50, 50), 2)
        self.assertEqual(hit(10, 50), 2)
        # 光标离开所有盒框：不命中。
        self.assertIsNone(hit(150, 150))

    def test_hit_test_only_answers_left_release_on_a_3d_canvas(self):
        renderer = self._OrthoRenderer()
        plotter = SimpleNamespace(
            interactor=None, renderer=renderer, height=lambda: 100,
        )
        self.analyzer.plotter = plotter
        self.analyzer._crop_box_widgets = self._hit_widgets()
        position = QPoint(10, 89)
        left_press = QMouseEvent(
            QEvent.MouseButtonPress, position, Qt.LeftButton, Qt.LeftButton, Qt.NoModifier
        )
        # 按下不算轻点：只有抬起时才判命中（拖动不误弹）。
        self.assertIsNone(self.analyzer._crop_box_selection_at_event(plotter, left_press))
        self.assertIsNone(self.analyzer._crop_box_selection_at_event(object(), self._left_release(plotter, 10, 10)))
        self.analyzer.current_render_context = {"view": "2d"}
        self.assertIsNone(self.analyzer._crop_box_selection_at_event(plotter, self._left_release(plotter, 10, 10)))

        self.analyzer.current_render_context = self.context
        self.assertEqual(
            self.analyzer._crop_box_selection_at_event(plotter, self._left_release(plotter, 10, 10)),
            1,
        )
        # 高 DPI：事件坐标按设备像素比换算后再算抓取半径。
        plotter.devicePixelRatioF = lambda: 2.0
        self.assertEqual(
            self.analyzer._crop_box_selection_at_event(plotter, self._left_release(plotter, 5, 5)),
            1,
        )
    def test_normal_coordinate_conversions_still_clamp_by_default(self):
        self.assertEqual(self.core.physical_to_logical("X", -3), 0)
        self.assertEqual(self.core.logical_to_physical("X", 4), 4)
        np.testing.assert_allclose(self.core.logical_to_render_bounds((-1, 4, -2, 6, -1, 6), (4, 5, 6)),
                                   (0, 200, 0, 200, 0, 200))
        np.testing.assert_allclose(self.core.render_to_logical_bounds((-50, 250, -50, 250, -50, 250), (4, 5, 6)),
                                   (0, 3, 0, 4, 0, 5))


if __name__ == "__main__":
    unittest.main()
